import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import { isGatewayControlHidden } from "../../shell/page-status";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import CircularProgress from "@mui/material/CircularProgress";
import Divider from "@mui/material/Divider";
import FormControlLabel from "@mui/material/FormControlLabel";
import FormLabel from "@mui/material/FormLabel";
import Radio from "@mui/material/Radio";
import RadioGroup from "@mui/material/RadioGroup";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";

import { apiPath } from "src/api/contracts/api-surface";
import { useOrganization } from "src/contexts/OrganizationContext";
import { LEVELS } from "src/pages/dashboard/settings/UserManagementV2/constant";

import {
  DetailRow,
  DetailSection,
  GatewayDetailDrawer,
  GatewayStatusChip,
} from "../../components/frame";
import {
  APP_STATUS,
  READINESS_LABELS,
  READINESS_STATUS,
  appDocs,
  appAuthText,
  appOneClickMode,
  authName,
  authType,
  catalogTools,
  choicesInOrder,
  connectChoices,
  categoryLabel,
  currentProvider,
  declaresWebhooks,
  heldBadgeLabel,
  heldReason,
  heldNextStep,
  isRestRuntimeUnconfigured,
  isManagedInstantApp,
  isSignInCredential,
  isSignInServer,
  placementText,
  signInServed,
  vendorStatusText,
} from "../catalog-model";
import {
  accountModes,
  CONNECT_PREFIX,
  LEAVE_WARNING,
  openSignIn,
  serverDisconnectTarget,
  serverSignIn,
  serverStartTarget,
} from "../connect-flow";
import {
  currentOwnRemoval,
  gatewayCleanupWarning,
  ownCleanupConfirmed,
  ownCleanupState,
  ownDisconnectTarget,
  OWN_DISCONNECT_UNKNOWN,
  vendorCleanupWarning,
} from "./connection-cleanup";
import { connectorHref, CUSTOM_SERVER_HREF } from "../links";
import { noticeRole, noticeSeverity } from "../notify";
import {
  formatManagedPrice,
  MANAGED_PRICE_UNAVAILABLE_LABEL,
  resolveManagedPricing,
} from "../managed-pricing";
import {
  markSaidAtDisconnect,
  markSignInResume,
  ownGrantScope,
  signInActionLabel,
  signInBlock,
  SIGN_IN_STORAGE_UNCHECKED,
  spendSignInResume,
  startFailureText,
} from "../signin-result";
import {
  useDisconnectAccount,
  useMemberConnectionCheck,
  useRefreshRemovalState,
  useRemoveConnector,
  useUpdateConnectionScope,
} from "../hooks/useConnectorCatalog";
import {
  defaultConnectionScope,
  isAppConnected,
  resolveConnectionScope,
  resolveOwnerLabel,
} from "../connection-scope";
import ConnectionScopePicker, {
  ConnectionScopeBadge,
} from "./ConnectionScopePicker";
import { useMCPOAuthApp } from "../hooks/useMCPOAuthApp";
import { useMCPSwitch } from "../hooks/useMCPSwitch";
import { useDrawerNotice } from "../hooks/useDrawerNotice";
import {
  myConnectionsRoute,
  useHoldAccountsWhile,
  useStartConnect,
} from "../hooks/useMyConnections";
import { ownAppOffer, useOwnOAuthApp } from "../hooks/useOwnOAuthApp";
import {
  KEY_SAVED_UNCHECKED,
  acknowledgeKeyReceipts,
  useKeyReceiptPending,
} from "../key-attempts";
import { MICROSOFT_HOLD_MESSAGE, registrationHold } from "../registration-copy";
import AccessControl, {
  AccessAdvanced,
  CatalogToolList,
} from "./AccessControl";
import AppLogo from "./AppLogo";
import CopyReferenceButton from "../../mcp/components/CopyReferenceButton";
import { MCP_CONNECT_OFF_NOTICE } from "../../mcp/hooks/useMCPReleaseFeatures";
import ConnectForm from "./ConnectForm";
import OwnOAuthApp from "./OwnOAuthApp";
import HostText from "./HostText";
import MCPOAuthApp from "./MCPOAuthApp";
import {
  AdvancedDisclosure,
  AppStatusChip,
  DisclosureButton,
  TierBadge,
} from "./chips";
import ConnectorSnippetPanel from "./ConnectorSnippetPanel";
import SignInAccounts from "./SignInAccounts";
import TryTool from "./TryTool";
import WebhookTriggers from "./WebhookTriggers";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import Iconify from "src/components/iconify";
import DisconnectLosses from "./DisconnectLosses";
import { useAffectedVirtualServerBundles } from "../hooks/useVirtualServerFate";
import RemovalHoldNotice from "./RemovalHoldNotice";
import {
  clearRemovalHold,
  NO_REMOVAL_STATUS,
  recordRemovalOwnCleanup,
  REMOVAL_NOT_SENT,
  useRemovalHolds,
} from "../removal-hold";
import {
  FRESH_SETUP_REMINDER,
  ORG_REMOVAL_SCOPE,
  orgRemovalScope,
  reconnectSetupText,
} from "./disconnect-losses";
import { PageLink } from "../../components/frame";

// A server is turned off only by `enabled: false` on it in the org's
// gateway configuration; no page has a switch for it. A server added from
// the catalog has no such flag, so disconnecting and connecting again
// turns the app back on.
function statusText(app, status, provider, canManage, signIn, canConnect) {
  if (status === APP_STATUS.CONNECTED) return `${app.name} is connected.`;
  if (status === APP_STATUS.OFF) {
    const off = app.servers.find((server) => server.enabled === false);
    if (!off) return null;
    return "This app is turned off. Agents cannot call its tools while it is off.";
  }
  if (
    status === READINESS_STATUS.UNCHECKED ||
    status === READINESS_STATUS.NOT_SIGNED_IN
  ) {
    return app.servers?.length ? `${app.name} is added.` : null;
  }
  if (status === APP_STATUS.NOT_CONNECTED) {
    const server = app.servers[0];
    const perUser = server.credential_mode === "per_user";
    const fact = `${app.name} is added, but the catalog does not report a connected account.`;
    if (!canConnect) return perUser ? `${app.name} is added.` : fact;
    if (signIn) {
      return perUser
        ? `${app.name} is added. Sign in to your own ${app.name} account so agents can call it for you.`
        : `${app.name} is added. Sign in to the organization's ${app.name} account so agents can call it.`;
    }
    if (!perUser && !canManage && signInServed(provider)) {
      return `${app.name} is added, but an Owner or Admin has not signed in to its account yet, so agents cannot call it.`;
    }
    return canManage ? `${fact} Disconnect it to remove it.` : fact;
  }
  if (status === APP_STATUS.NEEDS_KEY) {
    return `${app.name} is added, but its key is not stored, so the gateway cannot call it.`;
  }
  return null;
}

// Details describes auth without offering it, even for a held record.
function authFact(app, provider, server, held) {
  if (held) {
    switch (app.auth_kind) {
      case "oauth_dcr":
      case "oauth_client_needed":
        return "Sign in";
      case "api_key":
        return "API key";
      case "none":
        return "No key";
      default:
        // A held record can still name sign-in in its provider metadata.
        return (app.providers || []).some((card) =>
          isSignInCredential(card?.credential),
        )
          ? "Sign in"
          : "Method not listed";
    }
  }
  if (server) return savedMethodName(server, provider);
  return (
    appAuthText(app).replace(/\bsign-in\b/gi, "Sign in") || "Method not listed"
  );
}

function savedMethodName(server, provider) {
  if (isSignInServer(server, provider)) return "Sign in";
  if (server.credential_mode === "none") return "No key";
  return provider?.credential
    ? authName(provider.credential)
    : "Method not listed";
}

function documentation(app) {
  const docs = appDocs(app);
  if (
    !docs ||
    !/^https:\/\/[^/\s?#\\]+(?:[/?#]|$)/.test(docs.url) ||
    /\s/.test(docs.url)
  )
    return null;
  try {
    const url = new URL(docs.url);
    if (url.protocol !== "https:" || url.username || url.password) return null;
    return docs;
  } catch {
    return null;
  }
}

const touchTarget = { minHeight: { xs: 44, sm: undefined } };
const drawerLink = {
  ...touchTarget,
  display: "inline-flex",
  alignItems: "center",
  maxWidth: "100%",
  textDecoration: "underline",
  overflowWrap: "anywhere",
};

function Details({
  provider,
  app,
  server = null,
  gatewayId,
  canManage = false,
  held = false,
  ownAppPanel,
  savedRedirectUri,
}) {
  const stage = vendorStatusText(provider);
  const vendorStatus = ["Preview", "Beta"].includes(stage) ? stage : null;
  const docs = documentation(app);
  const serverUrl = docs?.endpoint ? docs.url : null;
  const serverAddress = serverUrl || provider?.url_template;
  const reference = server?.catalog_ref || provider?.catalog_ref;
  const managedInstant = isManagedInstantApp(app);
  const managedPricing = managedInstant
    ? resolveManagedPricing(app, provider)
    : null;
  const managedPriceLabel = managedInstant
    ? formatManagedPrice(managedPricing) || MANAGED_PRICE_UNAVAILABLE_LABEL
    : null;
  return (
    <DetailSection title="Details">
      <Box>
        <DetailRow label="Auth">
          {authFact(app, provider, server, held)}
        </DetailRow>
        {managedPriceLabel && (
          <DetailRow label="Managed pricing">
            <Box
              component="span"
              data-testid="drawer-managed-pricing"
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.75,
                flexWrap: "wrap",
              }}
            >
              <span>{managedPriceLabel}</span>
              {managedPricing?.free_on_failure && (
                <span>· Free on failure</span>
              )}
            </Box>
          </DetailRow>
        )}
        {docs && !docs.endpoint && (
          <DetailRow label="Docs">
            <PageLink color="text.link" href={docs.url} sx={drawerLink}>
              Open {app.name} docs
            </PageLink>
          </DetailRow>
        )}
        {canManage &&
          (serverAddress ||
            reference ||
            vendorStatus ||
            server?.virtual_server ||
            ownAppPanel ||
            savedRedirectUri) && (
            <Box sx={{ "& > div > button": touchTarget }}>
              <AdvancedDisclosure>
                {serverAddress && (
                  <DetailRow
                    label={serverUrl ? "Server URL" : "Server address"}
                    mono
                  >
                    {serverAddress}
                  </DetailRow>
                )}
                {reference && (
                  <DetailRow label="Catalog reference" mono>
                    {reference}
                  </DetailRow>
                )}
                {vendorStatus && (
                  <DetailRow label="Release stage">{vendorStatus}</DetailRow>
                )}
                {server && (
                  <AccessAdvanced
                    gatewayId={gatewayId}
                    server={server}
                    canManage
                  />
                )}
                {savedRedirectUri && (
                  <Box>
                    <TextField
                      fullWidth
                      label="Redirect URI"
                      size="small"
                      value={savedRedirectUri}
                      InputProps={{ readOnly: true }}
                    />
                    <CopyReferenceButton
                      value={savedRedirectUri}
                      label="Copy redirect URI"
                    />
                  </Box>
                )}
                {ownAppPanel}
              </AdvancedDisclosure>
            </Box>
          )}
      </Box>
    </DetailSection>
  );
}

Details.propTypes = {
  provider: PropTypes.object,
  app: PropTypes.object.isRequired,
  server: PropTypes.object,
  gatewayId: PropTypes.string,
  canManage: PropTypes.bool,
  held: PropTypes.bool,
  ownAppPanel: PropTypes.node,
  savedRedirectUri: PropTypes.string,
};

// Share the recognized app with only its bound `app` ID, never the current
// page's filters or transient parameters. "Link copied" is said inline, not in
// a toast; on clipboard failure the same sanitized URL is shown as selectable
// text (SPEC Step 8 copy handoff), never the browser address.
function CopyConnectorLink({ appId, label, variant = "text" }) {
  const url = new URL(connectorHref(appId), window.location.origin).href;
  const [result, setResult] = useState(null);
  const timer = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async () => {
    clearTimeout(timer.current);
    try {
      await navigator.clipboard.writeText(url);
      setResult("copied");
      timer.current = setTimeout(
        () => setResult((value) => (value === "copied" ? null : value)),
        4000,
      );
    } catch {
      setResult("fallback");
    }
  };
  return (
    <Box
      sx={{
        mt: variant !== "text" ? 1 : 0,
        display: "flex",
        gap: variant !== "text" ? 1 : 0.75,
        alignItems: "center",
        flexWrap: "wrap",
        minWidth: 0,
      }}
    >
      <Button
        size="small"
        variant={variant}
        color="primary"
        onClick={copy}
        sx={
          variant !== "text"
            ? touchTarget
            : {
                minWidth: 44,
                minHeight: 44,
                textAlign: "start",
                overflowWrap: "anywhere",
                maxWidth: "100%",
              }
        }
      >
        {label}
      </Button>
      <Typography
        component="span"
        role="status"
        typography="s2"
        color="text.secondary"
      >
        {result === "copied"
          ? "Link copied"
          : result === "fallback"
            ? "Copy the link below."
            : null}
      </Typography>
      {result === "fallback" && (
        <Typography
          typography="s2"
          aria-label="Connector link"
          sx={{
            flexBasis: "100%",
            overflowWrap: "anywhere",
            userSelect: "all",
          }}
        >
          {url}
        </Typography>
      )}
    </Box>
  );
}
CopyConnectorLink.propTypes = {
  appId: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  variant: PropTypes.oneOf(["text", "outlined", "contained"]),
};

// A member's one callout on an app they cannot connect: the app's state
// (`facts`), who can connect it, and a link to this drawer to send them.
function AdminNeeded({ app, facts = [], shared, absent, needsKey }) {
  return (
    <Alert severity="info">
      <AlertTitle>
        {shared
          ? absent
            ? "An admin needs to sign in to the organization's shared account."
            : "An admin can check the organization's shared sign-in."
          : needsKey
            ? "An admin needs to add the API key"
            : "An admin needs to connect this app"}
      </AlertTitle>
      {facts.map((fact) => (
        <Box component="span" key={fact} sx={{ display: "block" }}>
          {fact}
        </Box>
      ))}
      {!shared && (
        <Box component="span" sx={{ display: "block" }}>
          {needsKey
            ? `${app.name} is already added. An Owner or Admin can enter its API key.`
            : `An Owner or Admin can connect ${app.name}.`}
        </Box>
      )}
      <CopyConnectorLink
        key={app.id}
        appId={app.id}
        label="Copy link for an admin"
        variant="outlined"
      />
    </Alert>
  );
}

AdminNeeded.propTypes = {
  app: PropTypes.object.isRequired,
  facts: PropTypes.arrayOf(PropTypes.string),
  shared: PropTypes.bool,
  absent: PropTypes.bool,
  needsKey: PropTypes.bool,
};

// The drawer's title: the app's mark and name (the mark is decorative).
function Title({ app }) {
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "center", gap: 1.5 }}
    >
      <AppLogo app={app} size={36} />
      <Typography component="span" typography="m3">
        {app.name}
      </Typography>
    </Box>
  );
}

Title.propTypes = { app: PropTypes.object.isRequired };

// The provider picked in the connect form, while the app has no server yet
// and the pick was made for this app; null means the app's own provider.
function pickedProvider(app, picked) {
  if (!app || app.servers?.[0] || picked?.appId !== app.id) return null;
  return (
    (app.providers || []).find((card) => card.id === picked.providerId) || null
  );
}

// Whether the gateway refuses every call to an added server's tools, so no
// key can reach them: the app is not available in this release and the
// server is one the hold refuses. That is a sign-in server under Microsoft's
// hold (the API sets its start to microsoft_coming_soon, for this viewer),
// or a server added from FutureAGI's own provider (futureagi-rest), the one
// provider the gateway's admission governs: a pilot it does not serve. Any
// other server of a not-available app, such as the kept server of an app
// whose providers are unfinished, may still be served through its own
// virtual server, so Access control keeps its usual line for it.
function callsRefused(comingSoon, server) {
  return (
    comingSoon &&
    (server?.start?.reason === "microsoft_coming_soon" ||
      server?.provider === "futureagi-rest")
  );
}

const CAPABILITY = new Map([
  ["linear", "Track issues, projects and cycles in Linear."],
  ["asana", "Organize tasks and projects in Asana."],
  ["airtable", "Work with data in Airtable bases, tables and records."],
  ["box", "Search and manage files, folders and enterprise content in Box."],
]);

const PERSONAL_ACCOUNT = "With personal sign-in, agents use your account.";
const SHARED_SIGN_IN_ACCOUNT =
  "With shared sign-in, agents use one shared account.";
const KEY_ACCOUNT = "With an API key, agents use one shared account.";
const NO_ACCOUNT = "No account is needed.";

function accountOptions(provider) {
  if (!provider?.credential) return [];
  if (!isSignInCredential(provider.credential)) {
    return [
      authType(provider.credential) === "none" ? NO_ACCOUNT : KEY_ACCOUNT,
    ];
  }
  return accountModes(provider).map(({ id }) =>
    id === "user" ? PERSONAL_ACCOUNT : SHARED_SIGN_IN_ACCOUNT,
  );
}

function setupSequence(provider) {
  if (!isSignInCredential(provider?.credential))
    return "An Owner or Admin sets up this app once.";
  const options = accountOptions(provider);
  if (options.length === 2)
    return "An admin sets up sign-in first, then chooses who signs in.";
  if (options.includes(PERSONAL_ACCOUNT))
    return "An admin sets up sign-in first. Then each person signs in with their own account.";
  if (options.includes(SHARED_SIGN_IN_ACCOUNT))
    return "An admin sets up sign-in first. Then an admin signs in to one shared account.";
  return "An admin sets up sign-in first.";
}

const SETUP_ACTION = {
  managed_vendor: "Enable instantly",
  api_key: "Continue with API key",
  oauth: "Set up sign-in",
  none: "Continue without a key",
};

function optionSubtitle(provider) {
  const options = accountOptions(provider);
  if (options.includes(NO_ACCOUNT)) return NO_ACCOUNT;
  if (options.length === 2)
    return "Each person's own account or one shared account";
  if (options.includes(PERSONAL_ACCOUNT)) return "Each person's own account";
  return options.length ? "One shared account" : null;
}

function MethodPreview({ providers, selected, onChange }) {
  const labelId = useId();
  if (providers.length < 2) return null;
  const labels = providers.map((card) =>
    [authName(card.credential), optionSubtitle(card)]
      .filter(Boolean)
      .join(" · "),
  );
  return (
    <Box>
      <FormLabel
        id={labelId}
        sx={{ typography: "s2", fontWeight: 500, color: "text.primary" }}
      >
        Connect with
      </FormLabel>
      <RadioGroup
        aria-labelledby={labelId}
        value={selected}
        onChange={(event) => onChange(event.target.value)}
      >
        {providers.map((card, index) => (
          <FormControlLabel
            key={card.id}
            value={card.id}
            control={<Radio size="small" />}
            label={
              labels.indexOf(labels[index]) ===
              labels.lastIndexOf(labels[index])
                ? labels[index]
                : `${labels[index]} · Option ${labels.slice(0, index + 1).filter((label) => label === labels[index]).length}`
            }
            sx={touchTarget}
          />
        ))}
      </RadioGroup>
      <Typography typography="s2" color="text.secondary">
        Previewing:{" "}
        {authName(providers.find((card) => card.id === selected)?.credential)}
      </Typography>
    </Box>
  );
}

MethodPreview.propTypes = {
  providers: PropTypes.array.isRequired,
  selected: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
};

function drawerHeldReason(app) {
  const reason = heldReason(app);
  if (isRestRuntimeUnconfigured(app)) {
    return reason;
  }
  if (
    reason === "Microsoft sign-in is not open in this deployment yet." ||
    reason === "Google sign-in is not open in this deployment yet."
  ) {
    const account = reason.split(" ")[0];
    const reasonReported = [
      app.unavailable_reason,
      ...(app.providers || []).map((card) => card.connect?.reason),
      ...(app.servers || []).map((server) => server.start?.reason),
    ].some((code) => /^(google|microsoft)_coming_soon$/.test(code));
    if (reasonReported || authFact(app, null, null, true) === "Sign in") {
      return `${account} sign-in for ${app.name} is not open in this deployment yet.`;
    }
  }
  if (reason === `${app.name} sign-in is not open in this deployment yet.`)
    return `Sign-in for ${app.name} is not open in this deployment yet.`;
  if (app.auth_kind === "api_key")
    return `This deployment cannot send the API key the way ${app.name} needs.`;
  if (
    !app.auth_kind ||
    ["none", "api_key"].includes(app.auth_kind) ||
    reason.startsWith("Google sign-in is") ||
    reason.startsWith("Microsoft sign-in is")
  ) {
    return "This app cannot be connected from this catalog in this deployment.";
  }
  return reason;
}

function matchingSetup(setup, { appId, orgId, server, provider }) {
  // This GET is keyed by organization and catalog app, and reads that app's
  // canonical server ID. It cannot speak for another server of the same app.
  return Boolean(
    orgId &&
      server?.server_id === appId &&
      provider?.id === server.provider &&
      setup?.configured === true &&
      setup.mode === server.credential_mode,
  );
}

// Previewing the drawer never calls admission. Check only that the existing
// same-server POST can be constructed before offering an explicit attempt.
function hasSharedStartRoute(serverId) {
  try {
    return Boolean(
      apiPath("/agentcc/mcp/connect/{server_id}/start/", {
        server_id: serverId,
      }),
    );
  } catch {
    return false;
  }
}

function canTrySharedSignIn({
  configured,
  released,
  canManage,
  switchState,
  server,
  provider,
  signInState,
  method,
  setup,
  attempted,
}) {
  return (
    configured &&
    released &&
    canManage &&
    switchState === "on" &&
    hasSharedStartRoute(server.server_id) &&
    setup.gateway_synced !== false &&
    server.credential_mode === "shared" &&
    signInServed(provider) &&
    server.enabled === true &&
    server.start?.state !== "unavailable" &&
    (server.start?.state === "ready" || !server.start?.reason) &&
    !provider.connect?.reason &&
    !server.cleanup_pending &&
    // An ambiguous shared setup may already have a grant. This inventory
    // hint can veto a speculative start; it cannot confirm readiness.
    !server.connected &&
    !(server.accounts || []).some(
      (account) =>
        account.cleanup_pending ||
        (account.scope === "shared" && account.status === "active"),
    ) &&
    !attempted &&
    !method?.stored &&
    !method?.canStart &&
    ![
      READINESS_STATUS.UNCONFIRMED,
      READINESS_STATUS.REAUTH,
      READINESS_STATUS.CHECKING,
      APP_STATUS.OFF,
    ].includes(method?.status) &&
    signInState === "setup"
  );
}

// One app, on the gateway detail drawer: what it is, whether it is
// connected, the connect form, access control (read) and its facts, with
// Disconnect in the drawer's header once it is added. Connecting and
// disconnecting change the org's gateway config: Owner or Admin only. Anyone
// else gets no Connect, Save key or Disconnect and no key field, just one
// line that says why.
function SignInNotice({ message, variant, testId }) {
  const ref = useRef(null);
  useEffect(() => {
    ref.current?.focus();
  }, [message]);
  return (
    <Alert
      ref={ref}
      tabIndex={-1}
      severity={noticeSeverity(variant)}
      role={noticeRole(variant)}
      data-testid={testId}
    >
      <span>{message}</span>
    </Alert>
  );
}

SignInNotice.propTypes = {
  message: PropTypes.string.isRequired,
  variant: PropTypes.string.isRequired,
  testId: PropTypes.string,
};

export default function AppDetailDrawer({
  app,
  gatewayId,
  canManage: canManageOrg,
  canConnect = false,
  // The catalog reads but its write gate is affirmatively shut; an unread or
  // failed status is not a deployment limit.
  catalogWriteLimited = false,
  upstreamOAuth = false,
  oauthSignInReleased = upstreamOAuth,
  readiness,
  canStartSignIn = true,
  onRemovalConfirmed,
  onClose,
  paperRef,
  returnLabel,
  returnFilters,
  onCategory,
  onKeyDraft,
  onOAuthDraft,
  onRequestSetupExit,
  apps = [],
  onOpenApp,
  onOpenUsage,
  catalogRead,
  ownRead,
  signInReturn,
  signInViewerId,
  onCheckSignIn,
  onAccountNeedsSignIn,
  ownRemovalResults,
  recoveredSetup,
  onRecoveredSetup,
  // The catalog is the native connector catalog (IntegrationsSection
  // hasNativeCatalog, the same flag its rows use): an app with no connection
  // reads "Ready to connect", and the drawer offers copy-ready Virtual MCP
  // and SDK snippets for it.
  readyLabel = false,
  // { kind, url } from snippetBaseUrl: the address those snippets use.
  snippetBase,
  onQuickConnect,
  connectingAppId = null,
  recentlyConnectedIds,
  recentlyConnectedEntry = null,
  onClearRecentlyConnected,
  quickConnectInput = null,
  onClearQuickConnectInput,
}) {
  const [confirming, setConfirming] = useState(false);
  useEffect(() => {
    setConfirming(false);
  }, [app?.id, canConnect]);
  const { currentOrganizationId, orgLevel } = useOrganization();
  const removeConnector = useRemoveConnector(gatewayId);
  const disconnectAccount = useDisconnectAccount();
  const updateConnectionScope = useUpdateConnectionScope();
  const refreshRemoval = useRefreshRemovalState();
  const queryClient = useQueryClient();
  const keyReceiptPending = useKeyReceiptPending({
    orgId: currentOrganizationId,
    gatewayId,
    appId: app?.id,
  });
  const { holds, invalid, dismissInvalid, orgId, viewer } = useRemovalHolds();
  const hold = holds.find((record) => record.appSlug === app?.id);
  const accountScope = `${viewer}:${orgId}`;
  const scope = `${accountScope}:${app?.id}`;
  const [settled, setSettled] = useState(null);
  const receipt = settled?.scope === scope ? settled.hold : null;
  const [processingRemoval, setProcessingRemoval] = useState(null);
  // Retain the initiating review's known losses, never a second classifier
  // of the DELETE outcome. The hold/receipt owns the reviewed action class.
  const reviewedLosses = useRef(null);
  const liveRemoval =
    reviewedLosses.current?.scope === scope &&
    reviewedLosses.current.action.actionClass === (hold || receipt)?.actionClass
      ? reviewedLosses.current.action
      : null;
  const [setUpAgain, setSetUpAgain] = useState(false);
  if (setUpAgain && !receipt) setSetUpAgain(false);
  const [fresh, setFresh] = useState(null);
  const eligibility =
    fresh?.scope === scope
      ? fresh
      : recoveredSetup?.scope === scope
        ? recoveredSetup
        : null;
  const [checking, setChecking] = useState(false);
  const review = useRef(null);
  const holdOrReceipt = hold || receipt;
  const [ownProof, setOwnProof] = useState(null);
  const operation = holdOrReceipt?.operationId;
  const ownCurrent =
    upstreamOAuth &&
    ownRead?.isSuccess &&
    !ownRead.isFetching &&
    !ownRead.isStale;
  const relatedOwn = ownCurrent
    ? (ownRead.data || []).filter((row) =>
        holdOrReceipt?.serverIds?.includes(row.server_id),
      )
    : [];
  const knownCleanup = relatedOwn.filter((row) => {
    const response =
      ownProof?.operation === operation && ownProof.serverId === row.server_id
        ? ownProof.response
        : undefined;
    return ownCleanupState(row, response);
  });
  const ownCleanupIds = useRef(null);
  const pendingOwnIds = new Set(
    ownCleanupIds.current?.operation === operation
      ? ownCleanupIds.current?.ids
      : hold?.ownCleanup === "pending"
        ? hold.serverIds
        : [],
  );
  for (const row of knownCleanup) pendingOwnIds.add(row.server_id);
  for (const row of relatedOwn)
    if (ownCleanupConfirmed(row)) pendingOwnIds.delete(row.server_id);
  if (
    ownProof?.operation === operation &&
    ownProof?.response?.gateway_synced === true &&
    !knownCleanup.some((row) => row.server_id === ownProof.serverId)
  )
    pendingOwnIds.delete(ownProof.serverId);
  const ownBlocked = pendingOwnIds.size > 0;
  const hasRelatedOwnGrant = relatedOwn.some(
    (row) => row.status && row.status !== "revoked",
  );
  // Retain exactly the known blocked IDs in this drawer. A reload can only
  // recover the aggregate hold, so all affected IDs are checked after reload.
  useEffect(() => {
    ownCleanupIds.current = { operation, ids: pendingOwnIds };
  });
  const vendorWarning =
    holdOrReceipt?.localOutcome === "removed"
      ? relatedOwn
          .filter(
            (row) => row.status === "revoked" || row.cleanup_pending === true,
          )
          .map((row) =>
            vendorCleanupWarning(
              row.upstream_revocation,
              app?.vendor?.name || app?.name,
            ),
          )
          .find(Boolean)
      : undefined;
  useHoldAccountsWhile(
    holdOrReceipt?.localOutcome === "removed" && (ownBlocked || vendorWarning)
      ? holdOrReceipt.serverIds
      : [],
  );
  const ownDrawerCleanup = (app?.servers || [])
    .map(({ server_id }) => {
      const row = ownCurrent
        ? ownRead.data?.find((account) => account.server_id === server_id)
        : null;
      const response = currentOwnRemoval(
        row,
        ownRemovalResults?.[server_id],
      )?.response;
      return !canManageOrg || response ? ownCleanupState(row, response) : null;
    })
    .find(Boolean);
  // What the last change in this drawer came to, said here rather than in a
  // toast over the drawer (notify.js): one line, for the app it was made on.
  const appId = app?.id;
  const { notice, setNotice, noticeRef } = useDrawerNotice(appId);
  // While connectors are off for the organization, a connect or an OAuth app
  // save turns them on: the page banner says connectors are off, and the
  // forms' buttons say what the click does, with no alert of their own here.
  // Someone who may not turn connectors on reads nothing about it here,
  // whether or not the setting is read.
  const mcp = useMCPSwitch(gatewayId, { enabled: Boolean(app) });
  const canManage = canManageOrg && canConnect;
  // The drawer and the connect form share the picked provider: the drawer
  // describes the provider the add would use, and a provider configured as
  // an MCP OAuth app shows that configuration, never an add the API refuses
  // (oauth_configuration_required). Another app, or a closed drawer, starts
  // again from the app's own provider.
  const [picked, setPicked] = useState(null);
  const [editingScope, setEditingScope] = useState(null);
  const [viewingServer, setViewingServer] = useState(null);
  const [quickScope, setQuickScope] = useState(() =>
    defaultConnectionScope(app?.id),
  );
  const [advancedOAuthOpen, setAdvancedOAuthOpen] = useState(false);
  const [urlVarValues, setUrlVarValues] = useState({});
  const [urlVarError, setUrlVarError] = useState(null);
  const advancedOAuthId = useId();
  useEffect(() => {
    setQuickScope(defaultConnectionScope(app?.id));
    setAdvancedOAuthOpen(false);
    setUrlVarValues({});
    setUrlVarError(null);
  }, [app?.id]);
  const setupHeadingRef = useRef(null);
  const accessRef = useRef(null);
  if (picked && picked.appId !== app?.id) setPicked(null);

  const serverSelection =
    viewingServer?.appId === appId &&
    app?.servers?.find((entry) => entry.server_id === viewingServer.serverId);
  // With no recognized app (an invalid or still-loading address) nothing
  // from a previous app's readiness may describe the drawer.
  const overviewServer = app
    ? serverSelection || readiness?.primary?.server || app.servers?.[0] || null
    : null;
  const comingSoon = app?.status === APP_STATUS.COMING_SOON;
  const defaultProvider = currentProvider(app);
  const choices = choicesInOrder(
    connectChoices(
      (app?.providers || []).filter(
        (card) => oauthSignInReleased || !isSignInCredential(card.credential),
      ),
      defaultProvider,
      app?.default_provider,
    ),
    app?.default_provider,
  );
  // An offer removed by the release cannot stay selected as a setup method.
  const pickedCard = pickedProvider(app, picked);
  const provider = comingSoon
    ? null
    : app?.servers?.length
      ? defaultProvider
      : choices.find((card) => card === pickedCard) || choices[0] || null;
  const configureOAuth = provider?.connect?.configure_oauth === true;
  // A held app has no provider to connect with; the catalog's record of one
  // may still list its tools, which the drawer shows before connecting.
  const heldTools =
    comingSoon && app
      ? (app.providers || []).find(
          (card) => Array.isArray(card?.tools) && card.tools.length,
        ) || null
      : null;
  // An app the API lists with no provider and nothing added (a held app)
  // still names the tools its bundled catalog record lists.
  const offeredTools =
    app && comingSoon && !app.servers?.length && !heldTools
      ? catalogTools(app)
      : [];
  const ownApp = useOwnOAuthApp(upstreamOAuth ? provider : null, canManage);
  // A sign-in only the org's own OAuth app can serve waits for that app.
  const offer = ownAppOffer(provider);
  const ownAppMissing = provider?.connect?.state
    ? provider.connect.state !== "ready"
    : Boolean(ownApp.offer?.required) && !ownApp.loading && !ownApp.current;
  const registrationText =
    ownAppMissing && offer
      ? registrationHold(app.name, offer.clientGroup)
      : null;
  const holdText = !canConnect
    ? null
    : !canManage && registrationText
      ? registrationText.replace(
          "Add it below to connect.",
          "Ask an Owner or Admin to register it.",
        )
      : registrationText;
  const server = app?.servers?.[0] || null;
  const oauth = isSignInServer(server, provider);
  const editingKey = `${currentOrganizationId}:${gatewayId}:${appId}:${provider?.id}:${server?.server_id || "new"}`;
  const setupReadEnabled =
    Boolean(app) &&
    canConnect &&
    configureOAuth &&
    (Boolean(server) ||
      !canManage ||
      choices.length < 2 ||
      editingScope === editingKey);
  const oauthSetup = useMCPOAuthApp(app?.id, {
    providerId: provider?.id,
    enabled: setupReadEnabled,
  });
  const member = canConnect && !canManageOrg && !comingSoon;
  const memberCheck = useMemberConnectionCheck({
    scope,
    enabled: Boolean(appId && member && catalogRead?.refetch),
    catalogRead,
    ownRead:
      upstreamOAuth && ownRead?.refetch && myConnectionsRoute()
        ? ownRead
        : null,
    oauthRead: setupReadEnabled ? oauthSetup : null,
    configured: Boolean(server || oauthSetup.data?.configured),
  });
  const setupReported =
    upstreamOAuth && oauthSetup.isSuccess && oauthSetup.isFetchedAfterMount;
  const setupMode = oauthSetup.data?.mode;
  const setupKnown = configureOAuth && oauthSetup.data?.configured === true;
  // The app endpoint is scoped to the current org and canonical catalog app.
  // A fresh positive read can report that setup even when the list lacks its
  // server. With a server present, the fact requires a matching binding.
  const lateSavedSetup =
    !server &&
    setupKnown &&
    setupReported &&
    !oauthSetup.isFetching &&
    Boolean(currentOrganizationId) &&
    ((setupMode === "per_user" &&
      accountModes(provider).some(({ id }) => id === "user")) ||
      (setupMode === "shared" &&
        accountModes(provider).some(({ id }) => id === "agent")));
  const hasMatchingSetup =
    oauth &&
    setupReported &&
    matchingSetup(oauthSetup.data, {
      orgId: currentOrganizationId,
      appId,
      server,
      provider,
    });
  const awaitingSync = configureOAuth && Boolean(oauthSetup.syncState);
  const methodReadiness = readiness?.methods.find(
    (method) => method.server === server,
  );
  const setupStartBlocked =
    configureOAuth &&
    (!hasMatchingSetup ||
      catalogRead?.isFetching ||
      catalogRead?.isError ||
      oauthSetup.isFetching ||
      awaitingSync ||
      Boolean(oauthSetup.writeState) ||
      Boolean(hold) ||
      mcp.state !== "on" ||
      server?.enabled !== true ||
      server?.cleanup_pending ||
      (server?.start?.state && server.start.state !== "ready") ||
      methodReadiness?.status === READINESS_STATUS.UNCONFIRMED);
  const status =
    methodReadiness?.status ?? readiness?.status ?? READINESS_STATUS.UNCHECKED;
  const savedAccount = oauth && methodReadiness?.stored;
  const accountDetail = oauth ? methodReadiness?.detail : null;
  const serverId = server?.server_id;
  const ownRow =
    server?.credential_mode === "per_user"
      ? ownRead?.data?.find((row) => row.server_id === serverId)
      : null;
  const shared =
    server?.credential_mode === "shared" ||
    (!server && oauthSetup.data?.mode === "shared");
  const methodScope =
    provider && (server || oauthSetup.data?.configured)
      ? JSON.stringify([provider.id, serverId, shared ? "shared" : "user"])
      : null;
  const startScope = JSON.stringify([
    currentOrganizationId,
    signInViewerId,
    gatewayId,
    appId,
    methodScope,
  ]);
  const [resumed, setResumed] = useState(null);
  useEffect(() => {
    setResumed((current) => (current?.scope === startScope ? current : null));
  }, [startScope]);
  useEffect(() => {
    if (!oauthSignInReleased || !appId || !methodScope || hold || signInReturn)
      return undefined;
    const checkResume = () => {
      if (
        !spendSignInResume({
          orgId: currentOrganizationId,
          viewerId: signInViewerId,
          appId,
          methodScope,
        })
      )
        return;
      const record = { scope: startScope, checking: true, at: Date.now() };
      setResumed(record);
      const done = () =>
        setResumed((current) =>
          current === record ? { ...record, checking: false } : current,
        );
      if (onCheckSignIn) onCheckSignIn().then(done, done);
      else done();
    };
    const pageShown = (event) => {
      if (event.persisted) checkResume();
    };
    if (
      window.performance?.getEntriesByType?.("navigation")?.[0]?.type ===
      "back_forward"
    )
      checkResume();
    window.addEventListener("pageshow", pageShown);
    return () => window.removeEventListener("pageshow", pageShown);
  }, [
    appId,
    currentOrganizationId,
    hold,
    methodScope,
    oauthSignInReleased,
    onCheckSignIn,
    signInReturn,
    signInViewerId,
    startScope,
  ]);
  const resumedHere =
    oauthSignInReleased && resumed?.scope === startScope ? resumed : null;
  const checkingSignIn = Boolean(
    signInReturn?.checking || resumedHere?.checking,
  );
  const returnNotice =
    signInReturn?.notice ||
    (resumedHere && { message: SIGN_IN_STORAGE_UNCHECKED, variant: "info" });
  const saveUnknown = returnNotice?.message === SIGN_IN_STORAGE_UNCHECKED;

  // Match the offered POST to this server. Never substitute a constructed
  // target for an invalid offer. Only an Admin with a known shared setup may
  // try a start whose admission isn't known until the POST answers.
  const blockedStart =
    !app ||
    !canConnect ||
    !oauthSignInReleased ||
    !canStartSignIn ||
    hold ||
    memberCheck.checking ||
    memberCheck.failed ||
    ownDrawerCleanup ||
    overviewServer !== server ||
    comingSoon ||
    status === APP_STATUS.OFF ||
    status === READINESS_STATUS.UNCONFIRMED ||
    mcp.state === "off" ||
    setupStartBlocked ||
    ownAppMissing ||
    ownApp.loading ||
    // Legacy catalog offers can omit enabled. Configured OAuth above still
    // requires a positively enabled server; an explicitly off one never starts.
    server?.enabled === false ||
    server?.start?.state === "unavailable" ||
    ownRow?.cleanup_pending === true ||
    (ownRow?.start && ownRow.start.state !== "ready") ||
    (shared && !canManage) ||
    (configureOAuth && !shared && !canManage && !(orgLevel >= LEVELS.MEMBER));
  const offeredUrl = server?.start_url ?? ownRow?.start_url;
  const offeredStart =
    !blockedStart && oauth && serverStartTarget(offeredUrl, serverId);
  const legacyTarget =
    !blockedStart &&
    oauth &&
    !offeredUrl &&
    serverSignIn(server, provider, canManage);
  // Legacy connect links can use the server resource URL. Keep that route
  // distinct from a POST offer, and validate both shapes against this server.
  const legacyStart =
    serverStartTarget(legacyTarget, serverId) ||
    (!configureOAuth && serverDisconnectTarget(legacyTarget, serverId));
  const sharedNotSignedIn =
    !blockedStart &&
    configureOAuth &&
    canTrySharedSignIn({
      configured: hasMatchingSetup && !oauthSetup.isFetching,
      released: oauthSignInReleased,
      canManage,
      switchState: mcp.state,
      server,
      provider,
      signInState: "setup",
      method: methodReadiness,
      setup: oauthSetup.data,
    });
  const tryShared = !offeredUrl && !legacyStart && sharedNotSignedIn;
  const startServerId = serverId || appId;
  const startUrl =
    offeredStart ||
    (tryShared &&
      `${CONNECT_PREFIX}${encodeURIComponent(startServerId)}/start/`);
  const accountToolScope = ownGrantScope(
    ownRow,
    currentOrganizationId,
    signInViewerId,
  );
  const [disclosedRefusal, setDisclosedRefusal] = useState(null);
  const keepsToolsOpen = Boolean(
    accountToolScope && disclosedRefusal === accountToolScope,
  );
  const requiresAccountAction =
    savedAccount ||
    (ownRow?.status === "active" && status !== READINESS_STATUS.REAUTH) ||
    methodReadiness?.confirmed;
  // Back from the vendor without finishing: once reads made since then show
  // no working account and a sign-in that is ready, nothing is unknown. Drop
  // the resume, so the drawer offers that sign-in as a reopened one does. A
  // read still running or failed proves nothing and keeps the notice.
  const readSinceResume = (read) =>
    Boolean(read?.isSuccess) &&
    !read.isFetching &&
    read.dataUpdatedAt >= resumedHere?.at;
  const noAccountSaved = shared
    ? sharedNotSignedIn && readSinceResume(catalogRead)
    : ownRow &&
      ownRow.status !== "active" &&
      ownRow.start?.state === "ready" &&
      readSinceResume(catalogRead) &&
      readSinceResume(ownRead);
  if (
    resumedHere &&
    !checkingSignIn &&
    startUrl &&
    !requiresAccountAction &&
    noAccountSaved
  )
    setResumed(null);
  const clientRefused = signInReturn?.reason === "client_refused";
  const returnStorageUnknown =
    signInReturn?.notice?.message === SIGN_IN_STORAGE_UNCHECKED;
  const mayIssueStart =
    !checkingSignIn &&
    !resumedHere &&
    !clientRefused &&
    // A save-unknown return is not a typed refusal that offers another start.
    // Independently confirmed account-tools reauthentication still can.
    (!saveUnknown || keepsToolsOpen) &&
    (!(requiresAccountAction || returnStorageUnknown) || keepsToolsOpen);
  const startKey =
    startUrl && mayIssueStart
      ? JSON.stringify([startScope, startUrl, orgLevel])
      : null;
  const { start, pending: starting } = useStartConnect(startKey, startServerId);
  const [startError, setStartError] = useState(null);
  useEffect(() => {
    setStartError(null);
  }, [startKey]);
  const startSignIn = async () => {
    setStartError(null);
    if (!mayIssueStart) return;
    if (startUrl) {
      try {
        await start({ server_id: startServerId, start_url: startUrl }, null, {
          mode: shared ? "shared" : undefined,
          beforeNavigate: () =>
            markSignInResume({
              orgId: currentOrganizationId,
              viewerId: signInViewerId,
              appId,
              methodScope,
            }),
        });
      } catch (err) {
        setStartError({
          key: startKey,
          code: err.code,
          message: startFailureText(err, app.name, { typedOnly: true }),
        });
      }
    } else if (legacyStart) openSignIn(legacyStart);
  };
  const setupRefused = [
    "org_oauth_app_refused",
    "registration_host_changed",
  ].includes(startError?.code);
  const needsAdminReview = resumedHere || clientRefused || setupRefused;
  const signIn = mayIssueStart && !setupRefused && (startUrl || legacyStart);
  const signedIn = oauth && methodReadiness?.confirmed;
  const signInState = signedIn
    ? signInBlock({ appName: app.name, status, server, provider })
    : savedAccount
      ? { state: "account_saved" }
      : signIn && !keepsToolsOpen
        ? {
            state: "sign_in",
            label:
              status === READINESS_STATUS.REAUTH
                ? "Sign in again"
                : tryShared
                  ? "Try signing in to the organization's account"
                  : offeredStart && shared
                    ? "Sign in to the organization's account"
                    : signInActionLabel(app.name),
          }
        : { state: "start_unavailable" };
  // The account tools panel can issue the same authorized start on a typed
  // reauthentication refusal. An ordinary listing never proves readiness.
  const signInAgain = signIn ? startSignIn : undefined;
  const sharedMicrosoftHold =
    server?.credential_mode === "shared" &&
    server?.start?.reason === "microsoft_coming_soon";
  let text = null;
  if (app && !comingSoon) {
    if (sharedMicrosoftHold) text = MICROSOFT_HOLD_MESSAGE;
    else if (server && !provider && status !== APP_STATUS.OFF) {
      const fact = `${app.name} uses a provider the catalog no longer offers.`;
      text = canConnect
        ? `${fact} An organization Owner or Admin can disconnect it.`
        : fact;
    } else
      text = statusText(app, status, provider, canManage, signIn, canConnect);
  }
  // A pending readback or an off switch must not unmount an authorized repair.
  const needsKey = methodReadiness?.needsKey && server?.enabled === true;
  const addable =
    Boolean(provider) &&
    !methodReadiness?.keyUnconfirmed &&
    (oauthSignInReleased || !isSignInCredential(provider.credential)) &&
    ((!server && status === APP_STATUS.AVAILABLE) || needsKey);
  const rawApp = catalogRead?.data?.apps?.find((entry) => entry.id === app?.id);
  const freshCatalog =
    catalogRead?.isSuccess &&
    catalogRead.isFetchedAfterMount &&
    !catalogRead.isFetching;
  const freshAbsent =
    freshCatalog &&
    Array.isArray(rawApp?.servers) &&
    rawApp.servers.length === 0;
  const freshForHold =
    freshAbsent && catalogRead.dataUpdatedAt > Date.parse(hold?.mintedAt);
  const removalIsReading =
    Boolean(hold) &&
    ((processingRemoval?.scope === scope && hold?.phase !== "response_lost") ||
      catalogRead?.isFetching ||
      (upstreamOAuth && ownRead?.isFetching) ||
      (configureOAuth && oauthSetup.isFetching));
  const absentAndChecked =
    freshForHold &&
    (!upstreamOAuth ||
      (ownCurrent && ownRead.dataUpdatedAt > Date.parse(hold.mintedAt))) &&
    (!configureOAuth || (oauthSetup.isSuccess && !oauthSetup.data?.configured));
  useEffect(() => {
    if (!hold || hold.localOutcome !== "removed") return;
    if (knownCleanup.length) recordRemovalOwnCleanup(hold, "pending");
    else if (hold.ownCleanup === "pending" && !ownBlocked)
      recordRemovalOwnCleanup(hold, "none");
    if (
      !removalIsReading &&
      !ownBlocked &&
      !hasRelatedOwnGrant &&
      absentAndChecked &&
      hold.gatewaySynced === true &&
      Number.isFinite(hold.removalVersion)
    ) {
      // Commit the receipt before releasing the external-store hold. Otherwise
      // the hold update can briefly expose the ordinary app overview and setup
      // controls before React processes the receipt state update.
      if (receipt?.operationId !== hold.operationId) {
        setSettled({ scope, hold });
        setSetUpAgain(false);
      } else if (clearRemovalHold(hold, { freshAbsent: true })) {
        markSaidAtDisconnect(queryClient, hold.serverIds, {
          orgId,
          viewerId: viewer,
        });
      }
    }
  }, [
    absentAndChecked,
    hold,
    knownCleanup.length,
    ownBlocked,
    hasRelatedOwnGrant,
    removalIsReading,
    receipt?.operationId,
    scope,
    queryClient,
    orgId,
    viewer,
  ]);
  let eligibilityProblem = null;
  if (eligibility) {
    if (
      eligibility.pending ||
      catalogRead?.isFetching ||
      (upstreamOAuth && ownRead?.isFetching) ||
      (configureOAuth && canConnect && oauthSetup.isFetching)
    ) {
      eligibilityProblem = "Checking setup…";
    } else if (
      eligibility.failed ||
      !freshCatalog ||
      (upstreamOAuth && ownRead?.isError) ||
      (configureOAuth && canConnect && !oauthSetup.isSuccess)
    ) {
      eligibilityProblem = "We couldn't check setup eligibility.";
    } else if (
      rawApp?.servers?.length ||
      (configureOAuth && oauthSetup.data?.configured)
    ) {
      eligibilityProblem = "This setup is still listed.";
    } else if (
      !canManage ||
      !freshAbsent ||
      !addable ||
      ownAppMissing ||
      ownApp.loading ||
      mcp.state === "loading" ||
      mcp.state === "unread" ||
      (ownRead?.isSuccess &&
        ownRead.data?.some(
          (row) =>
            eligibility.serverIds?.includes(row.server_id) &&
            (row.cleanup_pending === true ||
              row.start?.reason === "cleanup_pending"),
        ))
    ) {
      eligibilityProblem = "Setup isn't available for this app right now.";
    }
  }
  useEffect(() => {
    if (!appId || !eligibility || eligibilityProblem || hold) return;
    if (eligibility === fresh) setFresh(null);
    else onRecoveredSetup?.(eligibility);
  }, [appId, eligibility, eligibilityProblem, fresh, hold, onRecoveredSetup]);
  const pendingRemoval = Boolean(receipt) && !hold && !setUpAgain;
  const oneClickMode = appOneClickMode(app);
  const justQuickConnected = Boolean(
    app?.id &&
      (recentlyConnectedEntry || recentlyConnectedIds?.has(app.id)) &&
      !server &&
      status !== APP_STATUS.CONNECTED,
  );
  const quickConnectGatewaySynced =
    recentlyConnectedEntry?.gatewaySynced !== false;

  // Normalize any `requires_input` payload returned by quick-connect for this app.
  const inputNextStep = String(
    quickConnectInput?.next_step || quickConnectInput?.mode || "",
  ).toLowerCase();
  const inputReason = String(quickConnectInput?.reason || "").toLowerCase();
  const inputMissingFields = Array.isArray(quickConnectInput?.missing_fields)
    ? quickConnectInput.missing_fields
    : [];
  const providerUrlVars = Array.isArray(provider?.url_variables)
    ? provider.url_variables
    : [];
  const rawUrlVarSpecs = Array.isArray(quickConnectInput?.url_variables)
    ? quickConnectInput.url_variables
    : inputNextStep === "url_variables" ||
        inputReason.includes("url_variable") ||
        (Array.isArray(quickConnectInput?.fields) &&
          quickConnectInput.fields.some(
            (f) => f?.in === "url_variable" || f?.kind === "url_variable",
          ))
      ? quickConnectInput?.fields ||
        (inputMissingFields.length > 0 ? inputMissingFields : providerUrlVars)
      : inputMissingFields.some((name) =>
            providerUrlVars.some(
              (spec) => (typeof spec === "string" ? spec : spec?.name) === name,
            ),
          )
        ? inputMissingFields
        : [];
  const requiredUrlVariables = rawUrlVarSpecs
    .map((item) => {
      if (typeof item === "string") {
        const match = providerUrlVars.find(
          (spec) => typeof spec === "object" && spec?.name === item,
        );
        return {
          name: item,
          label: match?.label || item.replace(/[_-]+/g, " "),
          description: match?.description || match?.help || "",
          placeholder: match?.example || match?.placeholder || "",
          required: match?.required !== false,
        };
      }
      if (item && typeof item === "object" && item.name) {
        return {
          name: String(item.name),
          label:
            item.label || String(item.name).replace(/[_-]+/g, " "),
          description: item.description || item.help || "",
          placeholder: item.placeholder || item.example || "",
          required: item.required !== false,
        };
      }
      return null;
    })
    .filter(Boolean);
  const requiresApiKeyInput = Boolean(
    quickConnectInput &&
      requiredUrlVariables.length === 0 &&
      (inputNextStep === "api_key" ||
        inputReason.includes("api_key") ||
        inputReason.includes("credential") ||
        inputMissingFields.some((f) =>
          ["api_key", "credential", "token", "secret"].includes(
            String(f).toLowerCase(),
          ),
        )),
  );
  const requiresOwnOAuthInput = Boolean(
    quickConnectInput &&
      requiredUrlVariables.length === 0 &&
      (inputNextStep === "own_oauth_app" ||
        inputReason === "client_missing" ||
        inputReason.includes("oauth_client") ||
        inputMissingFields.some((f) =>
          ["client_id", "client_secret", "oauth_client"].includes(
            String(f).toLowerCase(),
          ),
        )),
  );

  // When 1-click quick-connect works (platform OAuth, DCR OAuth, Instant, or
  // No-Auth), never dump normal users into MCPOAuthApp's 4-step wizard. Keep
  // legacy configure_oauth fixtures without `one_click: true` intact.
  const useDirectQuickConnect = Boolean(
    app &&
      !comingSoon &&
      !server &&
      !hold &&
      !pendingRemoval &&
      !justQuickConnected &&
      canManage &&
      canConnect &&
      oneClickMode &&
      typeof onQuickConnect === "function" &&
      !(configureOAuth && app.one_click !== true),
  );
  const selectedSetup = canManage && addable && !pendingRemoval;
  const writableSetup = selectedSetup && (!setupKnown || Boolean(server));
  const freshSetupNote =
    setUpAgain && liveRemoval
      ? reconnectSetupText(liveRemoval)
      : FRESH_SETUP_REMINDER;
  const editing =
    selectedSetup &&
    (editingScope === editingKey ||
      (!server && setUpAgain && choices.length === 1));
  useEffect(
    () => setEditingScope(null),
    [appId, currentOrganizationId, gatewayId],
  );
  // Open the requested existing form automatically when quick-connect answers
  // `requires_input` indicating api_key or own_oauth_app.
  useEffect(() => {
    if (!appId || !quickConnectInput || server) return;
    if (requiresApiKeyInput && canManage) {
      const keyCard = choices.find(
        (card) => authType(card?.credential) === "api_key",
      );
      if (keyCard) setPicked({ appId, providerId: keyCard.id });
      setEditingScope(editingKey);
    } else if (requiresOwnOAuthInput && canManage) {
      if (useDirectQuickConnect) {
        setAdvancedOAuthOpen(true);
      } else {
        setEditingScope(editingKey);
      }
    }
  }, [
    appId,
    canManage,
    choices,
    editingKey,
    quickConnectInput,
    requiresApiKeyInput,
    requiresOwnOAuthInput,
    server,
    useDirectQuickConnect,
  ]);
  useEffect(() => {
    if (editing) setupHeadingRef.current?.focus();
  }, [editing]);
  const showForm = editing && !configureOAuth;
  const memberOAuthSignIn =
    member &&
    signInState.state === "start_unavailable" &&
    oauthSetup.data?.configured === true &&
    oauthSetup.data?.mode === "per_user";
  const memberUnconfigured =
    !canManageOrg &&
    !server &&
    !comingSoon &&
    !setupKnown &&
    choices.length > 0;
  const sharedSetup =
    (server?.credential_mode === "shared" && oauth) ||
    (lateSavedSetup && setupMode === "shared");
  const memberCallout =
    member &&
    !signIn &&
    !savedAccount &&
    (memberUnconfigured ||
      (needsKey && Boolean(provider)) ||
      (sharedSetup &&
        oauthSignInReleased &&
        status !== APP_STATUS.OFF &&
        !server?.start?.reason &&
        status !== APP_STATUS.CONNECTED));
  const shouldReportSetupRead = setupReadEnabled && !comingSoon && !editing;
  const checkingSetup =
    shouldReportSetupRead &&
    !oauthSetup.data &&
    oauthSetup.isPending &&
    !oauthSetup.isError;
  const setupReadFailed = shouldReportSetupRead && oauthSetup.isError;
  const showOAuthApp =
    oauthSignInReleased &&
    canConnect &&
    configureOAuth &&
    !pendingRemoval &&
    !useDirectQuickConnect &&
    (server
      ? hasMatchingSetup && (canManageOrg || awaitingSync)
      : editing || (lateSavedSetup && awaitingSync));
  const memberGone =
    member &&
    memberCheck.wasConfigured &&
    !memberCheck.checking &&
    !memberCheck.failed &&
    freshAbsent &&
    (!configureOAuth || !oauthSetup.data?.configured);
  const offeredAccounts =
    (memberUnconfigured || editing || selectedSetup) && !server
      ? [
          ...new Set(
            (memberUnconfigured ? choices : [provider]).flatMap(accountOptions),
          ),
        ]
      : [];
  const intro =
    app &&
    (CAPABILITY.get(app.id) ||
      app.summary?.trim() ||
      app.description?.trim() ||
      "Capability not listed");
  const alternatives = comingSoon
    ? apps.filter(
        (candidate) =>
          candidate.servers?.some((entry) => entry.enabled !== false) ||
          (canConnect &&
            candidate.providers?.some(
              (card) =>
                oauthSignInReleased || !isSignInCredential(card.credential),
            )),
      )
    : [];
  const heldStep = comingSoon && heldNextStep(app, alternatives, { canManage });
  const customAllowed = comingSoon && canManage;
  const hasHeldAction = Boolean(
    (heldStep?.instead?.length && onOpenApp) ||
      customAllowed ||
      (server && canManage),
  );
  const canCheckSetup =
    (hasMatchingSetup || lateSavedSetup) &&
    !showOAuthApp &&
    !tryShared &&
    !starting &&
    canManage &&
    oauthSignInReleased &&
    !savedAccount &&
    !comingSoon;
  const needsCloseAction = comingSoon
    ? !hasHeldAction
    : !setupReadFailed &&
      (!canConnect ||
        checkingSetup ||
        (!writableSetup &&
          !memberCallout &&
          !pendingRemoval &&
          !showOAuthApp &&
          !canCheckSetup &&
          !tryShared &&
          !starting &&
          !signIn &&
          !methodReadiness?.canList &&
          status !== APP_STATUS.CONNECTED));
  // The footer already offers Done; the receipt does not repeat it.
  const footerDone =
    needsCloseAction &&
    !comingSoon &&
    canConnect &&
    Boolean(overviewServer) &&
    !oauth;
  const preview = selectedSetup && !server && !editing;
  const overviewProvider = overviewServer
    ? app?.providers?.find((card) => card.id === overviewServer.provider) ||
      null
    : provider || heldTools;
  const comparingSavedMethod = Boolean(server && overviewServer !== server);
  const overviewReadiness = comparingSavedMethod
    ? readiness?.methods.find((method) => method.server === overviewServer)
    : methodReadiness;
  const overviewStatus = comparingSavedMethod
    ? overviewReadiness?.status
    : status;
  const facets = app
    ? [app.ee_category, ...(app.categories || [])].filter(
        (id, index, all) => id && all.indexOf(id) === index,
      )
    : [];

  const removalAction = orgRemovalScope(app, {
    rawApp,
    ownRead,
    oauthSetup: oauthSetup.isError ? null : oauthSetup.data,
  });
  const affectedBundles = useAffectedVirtualServerBundles(app, {
    gatewayId,
    enabled: Boolean(app && canManage && removalAction),
    serverIds: removalAction?.serverIds,
  });
  const reviewSignature = JSON.stringify(removalAction);
  const beginReview = () => {
    review.current = {
      action: removalAction,
      signature: reviewSignature,
      scope,
      appId,
    };
    setConfirming(true);
  };
  const reviewed =
    confirming &&
    review.current?.scope === scope &&
    review.current?.signature === reviewSignature &&
    canManage &&
    !hold &&
    !catalogRead?.isFetching &&
    !catalogRead?.isError;
  useEffect(() => {
    if (confirming && !reviewed) setConfirming(false);
  }, [confirming, reviewed]);

  const disconnect = async () => {
    if (!reviewed || !review.current || processingRemoval?.scope === scope)
      return;
    const confirmed = review.current;
    review.current = null;
    reviewedLosses.current = confirmed;
    setNotice(null);
    setConfirming(false);
    setProcessingRemoval(confirmed);
    try {
      const removed = await removeConnector.mutateAsync({
        appId,
        actionClass: confirmed.action.actionClass,
        serverIds: confirmed.action.serverIds,
        orgId,
        viewer,
      });
      // Only a confirmed "removed" outcome lets the list say connectors stay
      // on; an unconfirmed or unknown outcome resolves with nothing.
      if (removed) {
        onClearRecentlyConnected?.(appId);
        onRemovalConfirmed?.();
      }
    } catch (err) {
      if (err?.message === REMOVAL_NOT_SENT)
        setNotice({ appId, message: REMOVAL_NOT_SENT, variant: "error" });
    } finally {
      setProcessingRemoval((current) =>
        current === confirmed ? null : current,
      );
    }
  };

  const retrying = useRef(false);
  const retryRow =
    !removalIsReading &&
    ownCurrent &&
    knownCleanup.find((row) =>
      ownDisconnectTarget(row.disconnect_url, row.server_id),
    );
  const retryRemoval = async () => {
    if (!retryRow || retrying.current || !canManageOrg) return;
    retrying.current = true;
    try {
      const serverId = retryRow.server_id;
      const response = await disconnectAccount.mutateAsync({
        url: ownDisconnectTarget(retryRow.disconnect_url, serverId),
      });
      if (response?.server_id === serverId && response.disconnected === true)
        setOwnProof({ operation, serverId, response });
    } catch {
      // A refusal does not resolve the hold. Revalidate before offering retry.
    } finally {
      retrying.current = false;
    }
  };
  const checkRemoval = async () => {
    setChecking(true);
    try {
      await refreshRemoval({ orgId: currentOrganizationId, appId });
    } catch {
      // A failed inventory read adds no evidence and leaves the hold intact.
    } finally {
      setChecking(false);
    }
  };
  const readEligibility = async (serverIds = eligibility?.serverIds) => {
    setFresh({ scope, serverIds, pending: true });
    try {
      await refreshRemoval({ orgId: currentOrganizationId, appId });
      setFresh({ scope, serverIds });
    } catch {
      setFresh({ scope, serverIds, failed: true });
    }
  };
  const startFresh = () => {
    if (
      !canManageOrg ||
      !hold ||
      ownBlocked ||
      !clearRemovalHold(hold, { explicit: true })
    )
      return;
    setPicked(null);
    setSettled(null);
    setProcessingRemoval(null);
    setNotice(null);
    readEligibility(hold.serverIds);
  };
  const closeDrawer = () => {
    acknowledgeKeyReceipts(queryClient, {
      orgId: currentOrganizationId,
      gatewayId,
      appId: app?.id,
    });
    setConfirming(false);
    setSettled(null);
    reviewedLosses.current = null;
    if (invalid) dismissInvalid();
    onClose();
  };

  // The notice, unless the drawer already says the same: a sign-in that
  // returned connected once the drawer reads signed in, or the outcome of a
  // disconnect once the app is added again.
  const shownNotice =
    notice &&
    notice.appId === appId &&
    !(notice.untilAdded && server) &&
    !(notice.kind === "connected" && signedIn) &&
    notice.message !== text
      ? notice
      : null;

  const startAction = signInState.state === "sign_in" && (
    <Box>
      <Typography typography="s2" color="text.secondary">
        You sign in at {app.name}. Review any permissions the app shows before
        you approve.
      </Typography>
      {server?.server_host && (
        <Typography typography="s2" color="text.secondary">
          The server at <HostText>{server.server_host}</HostText> gets the
          access. {LEAVE_WARNING}
        </Typography>
      )}
      <Typography typography="s2" color="text.secondary">
        Access may include tools that read, change or delete data.
      </Typography>
      <Button
        variant="contained"
        color="primary"
        size="small"
        disabled={Boolean(starting)}
        aria-busy={Boolean(starting)}
        sx={touchTarget}
        onClick={startSignIn}
      >
        {starting ? "Starting sign-in…" : signInState.label}
      </Button>
    </Box>
  );
  const returnCheckingNotice = (
    <Alert
      role="status"
      aria-label="Checking connection"
      severity="info"
      icon={<CircularProgress size={18} aria-hidden="true" />}
    >
      Checking connection…
    </Alert>
  );
  const renderAppBody =
    app &&
    !hold &&
    !pendingRemoval &&
    !eligibilityProblem &&
    !ownDrawerCleanup &&
    !memberCheck.checking &&
    !memberCheck.failed;

  return (
    <GatewayDetailDrawer
      open={Boolean(app)}
      onClose={closeDrawer}
      paperRef={paperRef}
      returnLabel={returnLabel}
      width={640}
      title={app ? <Title app={app} /> : ""}
      subtitle={
        app?.vendor?.name && app.vendor.name !== app.name
          ? app.vendor.name
          : undefined
      }
      actions={
        app &&
        removalAction &&
        canManage &&
        !hold &&
        !pendingRemoval &&
        !eligibilityProblem ? (
          <>
            <Button
              size="small"
              variant="outlined"
              onClick={beginReview}
              disabled={
                catalogRead?.isFetching ||
                catalogRead?.isError ||
                processingRemoval?.scope === scope
              }
              sx={{
                color: "text.primary",
                borderColor: "border.control",
              }}
            >
              {removalAction.label}
            </Button>
            <Typography typography="s3" color="text.secondary">
              {ORG_REMOVAL_SCOPE}
            </Typography>
          </>
        ) : null
      }
    >
      {app && canManageOrg && returnLabel && (
        <CopyConnectorLink
          key={app.id}
          appId={app.id}
          label="Copy link to this connector"
          variant="outlined"
        />
      )}
      {app && invalid && <Alert severity="info">{NO_REMOVAL_STATUS}</Alert>}
      {app && (hold || pendingRemoval) && (
        <RemovalHoldNotice
          hold={holdOrReceipt}
          appName={app.name}
          absent={freshForHold}
          settled={pendingRemoval}
          checking={checking || removalIsReading}
          noConnectionShown={Boolean(
            pendingRemoval && freshAbsent && !ownBlocked && !hasRelatedOwnGrant,
          )}
          vendorWarning={vendorWarning}
          cleanupWarning={
            ownBlocked
              ? knownCleanup.some((row) => ownCleanupState(row) === "gateway")
                ? gatewayCleanupWarning(app.name)
                : OWN_DISCONNECT_UNKNOWN
              : undefined
          }
          onRetryOwn={retryRow && canManageOrg ? retryRemoval : undefined}
          onCheckOwn={ownBlocked && !retryRow ? checkRemoval : undefined}
          retryingOwn={disconnectAccount.isPending}
          onCheck={hold && canManageOrg ? checkRemoval : undefined}
          onSetUpAgain={
            hold &&
            canManageOrg &&
            !ownBlocked &&
            !(
              hold.gatewaySynced === true &&
              Number.isFinite(hold.removalVersion)
            )
              ? startFresh
              : undefined
          }
          onClose={closeDrawer}
          onConnectAgain={
            pendingRemoval &&
            !ownBlocked &&
            canManage &&
            freshAbsent &&
            addable &&
            !ownAppMissing &&
            !ownApp.loading &&
            mcp.state !== "loading" &&
            mcp.state !== "unread"
              ? () => {
                  setSetUpAgain(true);
                  // The app-scoped query may still hold the removed server's
                  // configured receipt. Verify absence again.
                  if (configureOAuth && choices.length === 1)
                    void oauthSetup.checkAgain?.({ afterRemoval: true });
                }
              : undefined
          }
          freshNote={reconnectSetupText(
            liveRemoval || {
              signIn: holdOrReceipt?.actionClass === "setup_only",
            },
          )}
        />
      )}
      {app && !hold && eligibilityProblem && (
        <Alert severity="info" role="status">
          <Typography>{eligibilityProblem}</Typography>
          {eligibilityProblem !== "Checking setup…" && (
            <Button variant="outlined" onClick={() => readEligibility()}>
              Check again
            </Button>
          )}
          <Button variant="outlined" onClick={closeDrawer}>
            Back to Connectors
          </Button>
        </Alert>
      )}
      {app &&
        !hold &&
        !pendingRemoval &&
        ownDrawerCleanup &&
        !memberCheck.checking &&
        !memberCheck.failed && (
          <Alert severity="warning">
            <AlertTitle>Disconnect not finished</AlertTitle>
            {ownDrawerCleanup === "gateway"
              ? gatewayCleanupWarning(app.name)
              : OWN_DISCONNECT_UNKNOWN}
            <Typography>Check your account in Your accounts.</Typography>
            <Button variant="outlined" onClick={closeDrawer}>
              Back to Connectors
            </Button>
          </Alert>
        )}
      {app &&
        !hold &&
        (memberCheck.checking || memberCheck.failed) &&
        (memberCheck.checking && checkingSignIn ? (
          returnCheckingNotice
        ) : (
          <Alert
            severity={memberCheck.checking ? "info" : "warning"}
            role={memberCheck.checking ? "status" : "alert"}
          >
            {memberCheck.checking
              ? "Checking your connection…"
              : "Your connection could not be checked."}
            <Button
              variant="outlined"
              disabled={memberCheck.checking}
              onClick={memberCheck.recheck}
            >
              Check again
            </Button>
          </Alert>
        ))}
      {renderAppBody && (
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: 2.5,
            // On a phone a toast sits over the bottom of the drawer: the room
            // below the last row lets the content scroll clear of it.
            pb: { xs: 16, sm: 0 },
          }}
        >
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}>
            <Box
              sx={{
                display: "flex",
                flexWrap: "wrap",
                gap: 0.75,
                alignItems: "center",
              }}
            >
              <TierBadge
                provider={overviewProvider}
                connected={Boolean(overviewServer) || comingSoon}
              />
              {comingSoon ? (
                <GatewayStatusChip tone="neutral" label={heldBadgeLabel(app)} />
              ) : (
                <AppStatusChip
                  status={overviewStatus}
                  label={
                    overviewStatus === APP_STATUS.AVAILABLE &&
                    !pendingRemoval &&
                    !lateSavedSetup
                      ? readyLabel
                        ? "Ready to connect"
                        : "No connection shown"
                      : undefined
                  }
                />
              )}
              {(overviewStatus === APP_STATUS.CONNECTED ||
                isAppConnected(app)) && (
                <>
                  <ConnectionScopeBadge
                    scope={resolveConnectionScope(app)}
                    ownerLabel={resolveOwnerLabel(app)}
                  />
                  {readyLabel && (
                    <Button
                      size="small"
                      variant="outlined"
                      color="primary"
                      component={RouterLink}
                      href={paths.dashboard.gateway.connectorDetail(app.id)}
                      startIcon={
                        <Iconify icon="solar:arrow-right-up-linear" width={13} />
                      }
                      data-testid={`drawer-open-managed-mcp-btn-${app.id}`}
                    >
                      Open MCP page
                    </Button>
                  )}
                  <Button
                    size="small"
                    variant="outlined"
                    component={RouterLink}
                    href={`${paths.dashboard.gateway.connectors}?hub=calls&sub=analytics&connector_id=${encodeURIComponent(app.id)}`}
                    startIcon={
                      <Iconify icon="solar:chart-2-linear" width={13} />
                    }
                    data-testid={`drawer-connector-usage-btn-${app.id}`}
                    onClick={(event) => {
                      if (onOpenUsage) {
                        event.preventDefault();
                        onOpenUsage(app);
                      }
                    }}
                  >
                    Usage and logs
                  </Button>
                </>
              )}
              {facets.map((id) => {
                const label = categoryLabel(id);
                return (
                  <ButtonBase
                    key={id}
                    type="button"
                    aria-label={`Show ${label} apps`}
                    onClick={() => onCategory(id)}
                    sx={(theme) => ({
                      display: "inline-flex",
                      alignItems: "center",
                      height: { xs: 44, sm: 22 },
                      px: 1,
                      borderRadius: "9999px",
                      border: "1px solid",
                      borderColor: "divider",
                      bgcolor: alpha(theme.palette.text.primary, 0.04),
                      color: "text.secondary",
                      typography: "s3",
                      fontWeight: 500,
                      whiteSpace: "nowrap",
                      transition:
                        "background-color 140ms ease, border-color 140ms ease, color 140ms ease",
                      "&:hover": {
                        bgcolor: alpha(theme.palette.text.primary, 0.08),
                        borderColor: "border.strong",
                        color: "text.primary",
                      },
                      "&:focus-visible": {
                        outline: "2px solid",
                        outlineColor: "border.focus",
                        outlineOffset: 2,
                      },
                    })}
                  >
                    {label}
                  </ButtonBase>
                );
              })}
            </Box>
            <Box
              sx={{
                overflowWrap: "anywhere",
                p: 1.5,
                borderRadius: 1.25,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.default",
                display: "flex",
                flexDirection: "column",
                gap: 0.5,
              }}
            >
              <Typography
                component="h3"
                typography="s3"
                fontWeight="fontWeightMedium"
                color="text.secondary"
              >
                Overview
              </Typography>
              <Typography typography="s1" color="text.primary">
                {intro}
              </Typography>
            </Box>
            {Array.isArray(app.connectionMethods) &&
              app.connectionMethods.length > 1 && (
                <Box
                  data-testid="drawer-connection-methods"
                  sx={{
                    p: 1.5,
                    borderRadius: 1.25,
                    border: "1px solid",
                    borderColor: "divider",
                    bgcolor: "background.default",
                    display: "flex",
                    flexDirection: "column",
                    gap: 1,
                  }}
                >
                  <Typography
                    component="h3"
                    typography="s3"
                    fontWeight="fontWeightMedium"
                    color="text.secondary"
                  >
                    Connection methods ({app.connectionMethods.length})
                  </Typography>
                  {app.connectionMethods.map((method) => (
                    <Box
                      key={method.id}
                      data-testid={`drawer-connection-method-${method.id}`}
                      sx={{
                        display: "flex",
                        alignItems: "flex-start",
                        justifyContent: "space-between",
                        gap: 1,
                        pt: 0.75,
                        borderTop: "1px solid",
                        borderColor: "divider",
                      }}
                    >
                      <Box sx={{ minWidth: 0, flex: 1 }}>
                        <Typography
                          typography="s2"
                          fontWeight="fontWeightMedium"
                          color="text.primary"
                        >
                          {method.name}
                        </Typography>
                        <Typography typography="s3" color="text.secondary">
                          {[method.auth, method.runtime]
                            .filter(Boolean)
                            .join(" · ")}
                        </Typography>
                      </Box>
                      <GatewayStatusChip
                        tone={method.ready ? "healthy" : "neutral"}
                        label={method.ready ? "Ready" : "Unavailable"}
                      />
                    </Box>
                  ))}
                </Box>
              )}
            {!isGatewayControlHidden("connectorConnection") &&
              (overviewStatus === APP_STATUS.CONNECTED ||
                isAppConnected(app)) &&
              canManage && (
                <Box
                  data-testid="drawer-connection-scope-panel"
                  sx={{
                    p: 1.5,
                    borderRadius: 1.25,
                    border: "1px solid",
                    borderColor: "divider",
                    bgcolor: "background.paper",
                  }}
                >
                  <ConnectionScopePicker
                    value={resolveConnectionScope(app)}
                    disabled={updateConnectionScope.isPending}
                    onChange={(nextScope) => {
                      if (nextScope === resolveConnectionScope(app)) return;
                      updateConnectionScope.mutate({
                        appId: app.id,
                        connectionScope: nextScope,
                      });
                    }}
                  />
                </Box>
              )}
            {quickConnectInput && !server && (
              <Box
                data-testid="drawer-requires-input-panel"
                sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}
              >
                {quickConnectInput.message && (
                  <Alert
                    severity="info"
                    role="status"
                    data-testid="drawer-requires-input-alert"
                    onClose={
                      onClearQuickConnectInput
                        ? () => onClearQuickConnectInput(app.id)
                        : undefined
                    }
                  >
                    {quickConnectInput.message}
                  </Alert>
                )}
                {requiredUrlVariables.length > 0 &&
                  canManage &&
                  typeof onQuickConnect === "function" && (
                    <Box
                      component="form"
                      data-testid="drawer-url-variables-form"
                      onSubmit={(event) => {
                        event.preventDefault();
                        const cleaned = {};
                        for (const field of requiredUrlVariables) {
                          const raw = String(
                            urlVarValues[field.name] ?? "",
                          ).trim();
                          if (field.required && !raw) {
                            setUrlVarError(`Enter ${field.label}.`);
                            return;
                          }
                          if (raw) cleaned[field.name] = raw;
                        }
                        setUrlVarError(null);
                        onQuickConnect(app, {
                          scope: quickScope,
                          urlVariables: cleaned,
                          ...(pickedCard?.id
                            ? { providerId: pickedCard.id }
                            : {}),
                        });
                      }}
                      sx={{
                        p: 1.75,
                        borderRadius: 1.5,
                        border: "1px solid",
                        borderColor: "divider",
                        bgcolor: "background.paper",
                        display: "flex",
                        flexDirection: "column",
                        gap: 1.25,
                      }}
                    >
                      <Typography
                        component="h3"
                        typography="s2"
                        fontWeight="fontWeightMedium"
                        color="text.primary"
                      >
                        Required connection details
                      </Typography>
                      {requiredUrlVariables.map((field) => (
                        <TextField
                          key={field.name}
                          size="small"
                          fullWidth
                          required={field.required}
                          label={field.label}
                          placeholder={field.placeholder || undefined}
                          helperText={field.description || undefined}
                          value={urlVarValues[field.name] ?? ""}
                          disabled={connectingAppId === app.id}
                          inputProps={{
                            "data-testid": `quick-connect-url-var-${field.name}`,
                          }}
                          onChange={(event) => {
                            setUrlVarError(null);
                            setUrlVarValues((prev) => ({
                              ...prev,
                              [field.name]: event.target.value,
                            }));
                          }}
                        />
                      ))}
                      {urlVarError && (
                        <Alert severity="error" role="alert">
                          {urlVarError}
                        </Alert>
                      )}
                      <Box
                        sx={{
                          display: "flex",
                          alignItems: "center",
                          gap: 1,
                          flexWrap: "wrap",
                        }}
                      >
                        <Button
                          type="submit"
                          size="small"
                          variant="contained"
                          color="primary"
                          disabled={connectingAppId === app.id}
                          data-testid="quick-connect-url-var-submit"
                          startIcon={
                            connectingAppId === app.id ? (
                              <CircularProgress size={13} color="inherit" />
                            ) : undefined
                          }
                        >
                          {connectingAppId === app.id
                            ? "Connecting…"
                            : `Continue with ${app.name}`}
                        </Button>
                      </Box>
                    </Box>
                  )}
              </Box>
            )}
            {justQuickConnected && status !== APP_STATUS.CONNECTED && (
              <Alert
                severity={quickConnectGatewaySynced ? "success" : "info"}
                data-testid="drawer-quick-connected-alert"
              >
                {quickConnectGatewaySynced
                  ? `${app.name} is connected and ready for your agents.`
                  : "Saved, waiting for gateway."}
              </Alert>
            )}
            {useDirectQuickConnect && !editing && requiredUrlVariables.length === 0 && (
              <Box
                data-testid="drawer-quick-connect-panel"
                sx={{
                  p: 1.75,
                  borderRadius: 1.5,
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                  display: "flex",
                  flexDirection: "column",
                  gap: 1.5,
                }}
              >
                <ConnectionScopePicker
                  value={quickScope}
                  defaultScope={defaultConnectionScope(app.id)}
                  disabled={connectingAppId === app.id}
                  onChange={setQuickScope}
                />
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    flexWrap: "wrap",
                    gap: 1,
                  }}
                >
                  <Button
                    size="medium"
                    variant="contained"
                    color="primary"
                    disabled={connectingAppId === app.id}
                    data-testid="drawer-quick-connect-btn"
                    startIcon={
                      connectingAppId === app.id ? (
                        <CircularProgress size={14} color="inherit" />
                      ) : oneClickMode === "instant" ||
                        oneClickMode === "no_auth" ? (
                        <Iconify icon="solar:bolt-linear" width={15} />
                      ) : undefined
                    }
                    onClick={() =>
                      onQuickConnect(app, {
                        scope: quickScope,
                        ...(pickedCard?.id
                          ? { providerId: pickedCard.id }
                          : {}),
                      })
                    }
                  >
                    {connectingAppId === app.id
                      ? oneClickMode === "instant" || oneClickMode === "no_auth"
                        ? "Enabling…"
                        : "Connecting…"
                      : oneClickMode === "instant"
                        ? `Enable ${app.name} (Instant)`
                        : oneClickMode === "no_auth"
                          ? `Enable ${app.name}`
                          : `Continue with ${app.name}`}
                  </Button>
                  <Typography typography="s3" color="text.secondary">
                    {oneClickMode === "instant"
                      ? "No API key needed · billed from wallet/credits"
                      : oneClickMode === "no_auth"
                        ? "Zero setup · connects immediately"
                        : "1-click OAuth · no OAuth app setup required"}
                  </Typography>
                </Box>
                {choices.some(
                  (card) => authType(card?.credential) === "api_key",
                ) && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    data-testid="drawer-switch-api-key-btn"
                    onClick={() => {
                      const keyCard = choices.find(
                        (card) => authType(card?.credential) === "api_key",
                      );
                      if (keyCard) setPicked({ appId, providerId: keyCard.id });
                      setEditingScope(editingKey);
                    }}
                    sx={{ alignSelf: "flex-start" }}
                  >
                    Or connect with your own API key
                  </Button>
                )}
              </Box>
            )}
            {writableSetup &&
              !useDirectQuickConnect &&
              !editing &&
              !checkingSetup &&
              !setupReadFailed && (
                <Box
                  data-testid="drawer-primary-connect"
                  sx={{
                    display: "flex",
                    flexDirection: "column",
                    alignItems: "flex-start",
                    gap: 0.75,
                  }}
                >
                  <Button
                    size="medium"
                    variant="contained"
                    color="primary"
                    sx={{ ...touchTarget, minWidth: 160 }}
                    onClick={() => setEditingScope(editingKey)}
                  >
                    {needsKey
                      ? "Enter API key"
                      : authType(provider.credential) === "oauth" &&
                          app?.supports_platform_oauth === true
                        ? `Sign in with ${app.name}`
                        : SETUP_ACTION[authType(provider.credential)]}
                  </Button>
                  {!server && (
                    <Typography typography="s2" color="text.secondary">
                      {freshSetupNote}
                    </Typography>
                  )}
                </Box>
              )}
            {!writableSetup &&
              readyLabel &&
              !comingSoon &&
              !server &&
              !editing &&
              !checkingSetup &&
              !setupReadFailed &&
              !setupKnown &&
              !signIn &&
              !memberCallout && (
                <Box
                  data-testid="drawer-primary-connect"
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    flexWrap: "wrap",
                    gap: 1,
                  }}
                >
                  <Button
                    component={RouterLink}
                    href={CUSTOM_SERVER_HREF}
                    size="medium"
                    variant="contained"
                    color="primary"
                    sx={{ ...touchTarget, minWidth: 160 }}
                  >
                    Connect {app.name}
                  </Button>
                  <Typography typography="s3" color="text.secondary">
                    Configure via Virtual MCP or gateway servers
                  </Typography>
                </Box>
              )}
            {readyLabel && !comingSoon && (
              <ConnectorSnippetPanel
                appId={app.id}
                appName={app.name}
                baseUrl={snippetBase?.url}
                // Adding an app names its virtual server after it.
                virtualServer={
                  overviewServer
                    ? (overviewServer.virtual_server?.slug ?? null)
                    : app.id
                }
                placeholder={snippetBase?.kind !== "configured"}
              />
            )}
            {!comingSoon &&
              overviewReadiness?.keyUnconfirmed &&
              (keyReceiptPending ||
                overviewStatus !== READINESS_STATUS.UNCONFIRMED) && (
                <Alert
                  severity="warning"
                  action={
                    footerDone ? undefined : (
                      <Button variant="outlined" onClick={closeDrawer}>
                        Done
                      </Button>
                    )
                  }
                >
                  {overviewStatus !== READINESS_STATUS.UNCONFIRMED && (
                    <Typography component="h3" typography="s1">
                      {READINESS_LABELS[READINESS_STATUS.UNCONFIRMED]}
                    </Typography>
                  )}
                  {keyReceiptPending && KEY_SAVED_UNCHECKED}
                </Alert>
              )}
            {comingSoon && (
              <Typography typography="s2" color="text.secondary">
                {drawerHeldReason(app)}
              </Typography>
            )}
            {!comingSoon &&
              overviewServer?.provider &&
              !overviewProvider &&
              overviewStatus !== APP_STATUS.NEEDS_KEY && (
                <Typography typography="s2" color="text.secondary">
                  The catalog no longer offers the method used to add this app.
                </Typography>
              )}
            {selectedSetup && !server && (
              <Typography typography="s1" color="text.secondary">
                {setupSequence(provider)}
              </Typography>
            )}
            {memberUnconfigured &&
              (choices.length > 1 || offeredAccounts.length > 1) && (
                <Typography typography="s1" color="text.secondary">
                  An admin chooses how this app connects.
                </Typography>
              )}
            {offeredAccounts.map((option) => (
              <Typography key={option} typography="s2" color="text.secondary">
                {option}
              </Typography>
            ))}
            {preview && (
              <MethodPreview
                providers={choices}
                selected={provider.id}
                onChange={(providerId) => setPicked({ appId, providerId })}
              />
            )}
            {app.servers?.length > 1 && (
              // The theme's segmented control: the picked method is filled,
              // the others are bordered, so none reads as plain text.
              <ToggleButtonGroup
                exclusive
                size="small"
                aria-label="Compare saved connection methods"
                value={overviewServer?.server_id ?? null}
                onChange={(_event, serverId) => {
                  if (serverId !== null) setViewingServer({ appId, serverId });
                }}
                sx={{ flexWrap: "wrap", alignSelf: "flex-start" }}
              >
                {app.servers.map((entry) => (
                  <ToggleButton
                    key={entry.server_id}
                    value={entry.server_id}
                    sx={touchTarget}
                  >
                    {savedMethodName(
                      entry,
                      app.providers?.find((card) => card.id === entry.provider),
                    )}
                    {entry.credential_mode === "per_user"
                      ? " · Personal account"
                      : ""}
                  </ToggleButton>
                ))}
              </ToggleButtonGroup>
            )}
            {comparingSavedMethod && overviewReadiness?.detail && (
              <Typography typography="s2" color="text.secondary">
                {overviewReadiness.detail}
              </Typography>
            )}
            {comparingSavedMethod && (
              <Typography
                typography="s2"
                color="text.secondary"
              >{`This preview shows saved facts. The connection actions below apply to ${savedMethodName(server, provider)}.`}</Typography>
            )}
          </Box>

          <Box
            component="section"
            aria-label="Connection"
            sx={{
              display: "flex",
              flexDirection: "column",
              gap: 1.25,
              "&:empty": { display: "none" },
            }}
          >
            {shownNotice && (
              <Alert
                ref={noticeRef}
                severity={noticeSeverity(shownNotice.variant)}
                role={noticeRole(shownNotice.variant)}
                data-testid="drawer-notice"
              >
                {shownNotice.message}
              </Alert>
            )}
            {checkingSignIn
              ? returnCheckingNotice
              : returnNotice &&
                !startError && (
                  <SignInNotice {...returnNotice} testId="drawer-notice" />
                )}
            {resumedHere && !checkingSignIn && canManage && server && (
              <Typography typography="s2" color="text.secondary">
                You can review removal and set up this app again. This may not
                fix the sign-in.
              </Typography>
            )}
            {needsAdminReview &&
              !checkingSignIn &&
              !canManageOrg &&
              !memberCallout && (
                <AdminNeeded
                  app={app}
                  facts={["Ask an admin to check the setup."]}
                />
              )}
            {accountDetail &&
              !checkingSignIn &&
              (!comparingSavedMethod ||
                accountDetail !== overviewReadiness?.detail) && (
                <Typography typography="s2" color="text.secondary">
                  {accountDetail}
                </Typography>
              )}
            {(server ? oauth : lateSavedSetup) &&
              !comingSoon &&
              !showOAuthApp && (
                <Box>
                  <Typography
                    component="h3"
                    typography="s1"
                    fontWeight="fontWeightMedium"
                  >
                    Organization setup
                  </Typography>
                  <Typography typography="s2">
                    {hasMatchingSetup || lateSavedSetup
                      ? "OAuth app configured"
                      : methodReadiness?.savedSetup
                        ? "Sign-in server saved"
                        : "Sign-in setup not checked"}
                  </Typography>
                  {(hasMatchingSetup || lateSavedSetup) &&
                    oauthSetup.data?.gateway_synced === false &&
                    !signIn && (
                      <Typography typography="s2" color="text.secondary">
                        The organization saved its OAuth setup. The gateway has
                        not confirmed the change yet.
                      </Typography>
                    )}
                  {hasMatchingSetup &&
                    memberOAuthSignIn &&
                    oauthSetup.data?.gateway_synced !== false && (
                      <Typography
                        typography="s2"
                        color="text.secondary"
                      >{`Sign-in isn't available for ${app.name} here.`}</Typography>
                    )}
                </Box>
              )}
            {checkingSetup && (
              <Typography role="status" typography="s2">
                Checking sign-in setup…
              </Typography>
            )}
            {setupReadFailed && (
              <Alert
                severity="error"
                action={
                  <Button
                    variant="outlined"
                    color="inherit"
                    size="small"
                    onClick={() => oauthSetup.refetch()}
                  >
                    Try again
                  </Button>
                }
              >
                Sign-in setup could not be checked.
              </Alert>
            )}
            {canCheckSetup && (
              <Box>
                <Button
                  size="small"
                  variant="outlined"
                  disabled={oauthSetup.isFetching}
                  sx={touchTarget}
                  onClick={() => oauthSetup.refetch()}
                >
                  Check again
                </Button>
              </Box>
            )}
            {signedIn ? (
              <Alert severity="success">{signInState.text}</Alert>
            ) : (
              text &&
              !configureOAuth &&
              !memberCallout && (
                <Alert
                  severity={
                    status === APP_STATUS.CONNECTED ? "success" : "info"
                  }
                >
                  {text}
                </Alert>
              )
            )}
            {status === APP_STATUS.CONNECTED &&
              provider &&
              isSignInCredential(provider.credential) && (
                <Typography typography="s2" color="text.secondary">
                  {placementText(provider.credential)}
                </Typography>
              )}
            {!showOAuthApp && startAction}
            {startError?.key === startKey && startError && (
              <SignInNotice message={startError.message} variant="error" />
            )}
            {holdText && !memberCallout && (
              <Typography typography="s2" color="text.secondary">
                {holdText}
              </Typography>
            )}
            {!canConnect && catalogWriteLimited && !comingSoon && (
              <Alert severity="info">{MCP_CONNECT_OFF_NOTICE}</Alert>
            )}
            {editing && (
              <Box>
                <Button
                  variant="outlined"
                  sx={touchTarget}
                  onClick={() => {
                    const leaveSetup = () => setEditingScope(null);
                    if (onRequestSetupExit) onRequestSetupExit(leaveSetup);
                    else leaveSetup();
                  }}
                >
                  Back to overview
                </Button>
              </Box>
            )}
            {editing && !configureOAuth && (
              <Typography
                ref={setupHeadingRef}
                component="h3"
                tabIndex={-1}
                typography="s1"
                fontWeight="fontWeightMedium"
              >
                {SETUP_ACTION[authType(provider.credential)]}
              </Typography>
            )}
            {!server &&
              canManage &&
              ((showForm && !configureOAuth) ||
                (showOAuthApp && !oauthSetup.data?.configured)) && (
                <Typography typography="s2" color="text.secondary">
                  {freshSetupNote}
                </Typography>
              )}
            {canConnect && showForm && (
              <ConnectForm
                key={editingKey}
                gatewayId={gatewayId}
                app={app}
                provider={provider}
                providers={server ? [provider] : choices}
                onProvider={(providerId) => setPicked({ appId, providerId })}
                server={needsKey ? server : null}
                onDirtyChange={onKeyDraft}
                onDone={closeDrawer}
                held={ownAppMissing || ownApp.loading}
                mcp={mcp}
              />
            )}
            {memberGone && (
              <Typography>
                This app&apos;s setup is no longer listed for your organization.
              </Typography>
            )}
            {memberCallout && (
              <AdminNeeded
                key={appId}
                app={app}
                facts={[
                  configureOAuth || sharedSetup || needsKey ? null : text,
                  !sharedSetup ? holdText : null,
                ].filter(Boolean)}
                shared={sharedSetup}
                absent={
                  methodReadiness?.status === READINESS_STATUS.NOT_SIGNED_IN
                }
                needsKey={needsKey}
              />
            )}
          </Box>

          {/* Personal tools are an authorized read, not a shared test run. */}
          {canConnect &&
            server &&
            !checkingSignIn &&
            (server.credential_mode === "per_user"
              ? methodReadiness?.canList || keepsToolsOpen
              : canManage &&
                (!oauth || oauthSignInReleased) &&
                methodReadiness?.confirmed) && (
              <TryTool
                key={JSON.stringify([startScope, accountToolScope])}
                gatewayId={gatewayId}
                app={app}
                server={server}
                canManage={canManage}
                onSignIn={signInAgain}
                returnFilters={returnFilters}
                startingSignIn={Boolean(starting)}
                onNeedsSignIn={() => {
                  setDisclosedRefusal(accountToolScope);
                  if (accountToolScope)
                    onAccountNeedsSignIn?.(accountToolScope);
                }}
                onHideAccountTools={() => setDisclosedRefusal(null)}
              />
            )}
          {showOAuthApp && (
            <MCPOAuthApp
              key={`${currentOrganizationId}:${gatewayId}:${app.id}:${provider.id}`}
              app={app}
              provider={provider}
              canManage={canManage}
              mcp={mcp}
              onDirtyChange={onOAuthDraft}
              setup={oauthSetup}
              viewerStatus={methodReadiness?.status}
              startAction={startAction}
              focusOnOpen={editing}
              showAcknowledgedHost={!signInReturn && !resumedHere}
              removalHelp={
                canManage &&
                removalAction &&
                removalAction.actionClass !== "key_or_no_auth"
                  ? `To change the provider, client or account mode, choose ${removalAction.label}, then set up the app again.`
                  : null
              }
              showProviderHelp={!server?.accounts?.length}
            />
          )}
          {canConnect && (
            <SignInAccounts
              app={app}
              server={server}
              canManage={canManage}
              readiness={methodReadiness}
              ownRead={ownRead}
              help={
                isSignInCredential(provider?.credential)
                  ? provider.credential.help || undefined
                  : undefined
              }
            />
          )}
          {oauthSignInReleased &&
            canConnect &&
            useDirectQuickConnect &&
            (ownApp.offer || configureOAuth) && (
              <Box
                data-testid="advanced-custom-oauth-disclosure"
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1.5,
                  p: 1.5,
                  bgcolor: "background.paper",
                }}
              >
                <DisclosureButton
                  open={advancedOAuthOpen}
                  controls={advancedOAuthId}
                  onToggle={() => setAdvancedOAuthOpen((open) => !open)}
                >
                  Use your own OAuth app (Advanced)
                </DisclosureButton>
                {advancedOAuthOpen && (
                  <Box id={advancedOAuthId} sx={{ mt: 1.5 }}>
                    {ownApp.offer ? (
                      <OwnOAuthApp app={app} ownApp={ownApp} />
                    ) : (
                      <MCPOAuthApp
                        key={`adv-${currentOrganizationId}:${gatewayId}:${app.id}:${provider?.id}`}
                        app={app}
                        provider={provider}
                        canManage={canManage}
                        mcp={mcp}
                        onDirtyChange={onOAuthDraft}
                        setup={oauthSetup}
                        viewerStatus={methodReadiness?.status}
                        startAction={startAction}
                        showAcknowledgedHost={!signInReturn && !resumedHere}
                        showProviderHelp={!server?.accounts?.length}
                      />
                    )}
                  </Box>
                )}
              </Box>
            )}
          {oauthSignInReleased &&
            canConnect &&
            ownApp.offer &&
            editing &&
            (ownApp.offer.required || ownApp.current ? (
              <OwnOAuthApp app={app} ownApp={ownApp} />
            ) : (
              <Box
                component="details"
                data-testid="custom-oauth-disclosure"
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1.5,
                  p: 1.5,
                  bgcolor: "background.paper",
                }}
              >
                <Box
                  component="summary"
                  sx={{
                    cursor: "pointer",
                    typography: "s2",
                    fontWeight: 500,
                    color: "text.secondary",
                    "&:hover": { color: "text.primary" },
                  }}
                >
                  Use your own OAuth app (custom client ID and secret)
                </Box>
                <Box sx={{ mt: 1.5 }}>
                  <OwnOAuthApp app={app} ownApp={ownApp} />
                </Box>
              </Box>
            ))}
          {(overviewProvider || overviewServer) && (
            <>
              <Divider />
              <Box ref={accessRef} tabIndex={-1}>
                <AccessControl
                  gatewayId={gatewayId}
                  canManage={canManage}
                  provider={overviewProvider}
                  offeredProviders={memberUnconfigured ? choices : undefined}
                  connectionMethod={
                    overviewServer
                      ? savedMethodName(overviewServer, overviewProvider)
                      : canManage && !comingSoon && overviewProvider
                        ? authName(overviewProvider.credential)
                        : undefined
                  }
                  server={overviewServer}
                  held={callsRefused(comingSoon, overviewServer)}
                  unavailable={comingSoon}
                  advanced={false}
                  member={!canManageOrg}
                  handingOff={memberCallout && !server}
                  signsIn={signInState?.state === "sign_in" && !awaitingSync}
                  canListAccountTools={
                    overviewReadiness?.canList && !checkingSignIn
                  }
                  confirmed={overviewStatus === APP_STATUS.CONNECTED}
                />
              </Box>
            </>
          )}
          {offeredTools.length > 0 && (
            <>
              <Divider />
              <CatalogToolList tools={offeredTools} />
            </>
          )}
          {!comingSoon &&
            overviewServer &&
            declaresWebhooks(overviewProvider) && (
              <>
                <Divider />
                <WebhookTriggers
                  key={`${currentOrganizationId}:${overviewServer.server_id}`}
                  appName={app.name}
                  serverId={overviewServer.server_id}
                  orgId={currentOrganizationId}
                  viewerId={signInViewerId}
                  status={overviewStatus}
                />
              </>
            )}
          <Divider />
          <Details
            provider={overviewProvider}
            app={app}
            server={overviewServer}
            gatewayId={gatewayId}
            canManage={canManageOrg}
            held={comingSoon}
            savedRedirectUri={
              lateSavedSetup &&
              !showOAuthApp &&
              typeof oauthSetup.data?.redirect_uri === "string"
                ? oauthSetup.data.redirect_uri
                : undefined
            }
            ownAppPanel={
              oauthSignInReleased &&
              canConnect &&
              ownApp.offer &&
              server &&
              !editing ? (
                <OwnOAuthApp app={app} ownApp={ownApp} />
              ) : null
            }
          />
          {comingSoon && (
            <HeldNextStep
              step={heldStep}
              calendar={app.id === "google-calendar"}
              onOpenApp={onOpenApp}
              customAllowed={customAllowed}
              removalAvailable={Boolean(server && canManage)}
              member={!canManageOrg}
            />
          )}
          {needsCloseAction && (
            <Box>
              <Button
                size="small"
                variant="contained"
                color="primary"
                sx={touchTarget}
                onClick={closeDrawer}
              >
                {!comingSoon && canConnect && overviewServer && !oauth
                  ? "Done"
                  : "Back to Connectors"}
              </Button>
            </Box>
          )}
          {!canManageOrg &&
            !oauth &&
            overviewStatus === APP_STATUS.CONNECTED && (
              <Box>
                <Button
                  size="small"
                  variant="outlined"
                  sx={touchTarget}
                  onClick={() => accessRef.current?.focus()}
                >
                  View access control
                </Button>
              </Box>
            )}
        </Box>
      )}

      {app && canManage && (
        <DisconnectLosses
          open={Boolean(reviewed)}
          app={app}
          action={review.current?.action || removalAction}
          gatewayId={gatewayId}
          affectedBundles={affectedBundles}
          onClose={() => setConfirming(false)}
          onConfirm={disconnect}
        />
      )}
    </GatewayDetailDrawer>
  );
}

function HeldNextStep({ step, calendar, onOpenApp, customAllowed, member }) {
  const alternatives = onOpenApp ? step?.instead || [] : [];
  const hasGuidance = Boolean(step?.text);
  if (!alternatives.length && !customAllowed && !hasGuidance) return null;
  return (
    <Box
      data-testid="held-next-step"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1,
        alignItems: "flex-start",
      }}
    >
      {step?.text && (
        <Typography typography="s2" color="text.secondary">
          {step.text}
        </Typography>
      )}
      {step?.docsUrl && (
        <PageLink color="text.link" href={step.docsUrl} sx={drawerLink}>
          Connectors runtime docs
        </PageLink>
      )}
      {alternatives.length > 0 && (
        <Typography
          component="h3"
          typography="s1"
          fontWeight="fontWeightMedium"
        >
          {calendar ? "Scheduling alternatives" : "Other apps to try"}
        </Typography>
      )}
      {member && alternatives.length > 0 && (
        <Typography typography="s2" color="text.secondary">
          An Owner or Admin can connect an alternative.
        </Typography>
      )}
      {alternatives.map((target) => (
        <Button
          key={target.id}
          size="small"
          variant="outlined"
          sx={touchTarget}
          onClick={() => onOpenApp(target)}
        >
          View {target.name}
        </Button>
      ))}
      {customAllowed && (
        <>
          <PageLink color="text.link" to={CUSTOM_SERVER_HREF} sx={drawerLink}>
            Use a custom MCP server
          </PageLink>
          <Typography typography="s2" color="text.secondary">
            If you have an MCP server URL, you can add it separately.
          </Typography>
        </>
      )}
    </Box>
  );
}
HeldNextStep.propTypes = {
  step: PropTypes.shape({
    text: PropTypes.string,
    docsUrl: PropTypes.string,
    instead: PropTypes.arrayOf(
      PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
    ).isRequired,
  }),
  calendar: PropTypes.bool,
  onOpenApp: PropTypes.func,
  customAllowed: PropTypes.bool,
  removalAvailable: PropTypes.bool,
  member: PropTypes.bool,
};

AppDetailDrawer.propTypes = {
  readyLabel: PropTypes.bool,
  snippetBase: PropTypes.shape({
    kind: PropTypes.string,
    url: PropTypes.string,
  }),
  apps: PropTypes.arrayOf(PropTypes.object),
  onOpenApp: PropTypes.func,
  onOpenUsage: PropTypes.func,
  app: PropTypes.object,
  gatewayId: PropTypes.string,
  canConnect: PropTypes.bool,
  catalogWriteLimited: PropTypes.bool,
  canManage: PropTypes.bool.isRequired,
  upstreamOAuth: PropTypes.bool,
  oauthSignInReleased: PropTypes.bool,
  signInReturn: PropTypes.object,
  signInViewerId: PropTypes.string,
  onCheckSignIn: PropTypes.func,
  onAccountNeedsSignIn: PropTypes.func,
  readiness: PropTypes.object,
  canStartSignIn: PropTypes.bool,
  onRemovalConfirmed: PropTypes.func,
  catalogRead: PropTypes.object,
  ownRead: PropTypes.object,
  ownRemovalResults: PropTypes.object,
  recoveredSetup: PropTypes.object,
  onRecoveredSetup: PropTypes.func,
  onClose: PropTypes.func.isRequired,
  paperRef: PropTypes.object,
  returnLabel: PropTypes.string,
  returnFilters: PropTypes.object,
  onKeyDraft: PropTypes.func,
  onOAuthDraft: PropTypes.func,
  onRequestSetupExit: PropTypes.func,
  onCategory: PropTypes.func.isRequired,
  onQuickConnect: PropTypes.func,
  connectingAppId: PropTypes.string,
  recentlyConnectedIds: PropTypes.instanceOf(Set),
  recentlyConnectedEntry: PropTypes.object,
  onClearRecentlyConnected: PropTypes.func,
  quickConnectInput: PropTypes.object,
  onClearQuickConnectInput: PropTypes.func,
};
