import React, {
  useId,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import FormLabel from "@mui/material/FormLabel";
import Radio from "@mui/material/Radio";
import RadioGroup from "@mui/material/RadioGroup";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";
import { useQueryClient } from "@tanstack/react-query";

import { useOrganization } from "src/contexts/OrganizationContext";
import { GATEWAY_CONFIG_QUERY_KEY } from "../../providers/hooks/gatewayConfigCache";

import Iconify from "src/components/iconify";

import {
  authLabel,
  choicesInOrder,
  credentialHelpLink,
  hasStructuredAuthCapabilities,
  heldReason,
  isManagedVendorCredential,
  isManagedVendorReady,
  isOneClickOAuthProvider,
  READINESS_LABELS,
  READINESS_STATUS,
  isSignInCredential,
  placementText,
} from "../catalog-model";
import { accountModes, connectTarget, openSignIn } from "../connect-flow";
import {
  addRequestBody,
  customerParts,
  keyProblem,
  needsKey,
  partChoices,
  partValueProblems,
  secretParts,
  urlVariableProblems,
} from "../connect-request";
import {
  CATALOG_QUERY_KEY,
  useAddConnector,
  useStoreConnectorKey,
} from "../hooks/useConnectorCatalog";
import { useStartConnect } from "../hooks/useMyConnections";
import { useReportConnectorDraft } from "../hooks/useConnectorNavigationGuard";
import {
  keyAttemptScope,
  keyAttemptsFor,
  KEY_SAVED_UNCHECKED,
} from "../key-attempts";
import {
  CONNECT_AND_TURN_ON,
  MCP_MAY_TURN_ON,
  turnOnRefusal,
  waitsForMCPSwitch,
} from "../mcp-turn-on";
import { notify } from "../notify";
import {
  formatManagedPrice,
  MANAGED_PRICE_UNAVAILABLE_LABEL,
  resolveManagedPricing,
} from "../managed-pricing";
import { CONNECTION_SCOPES, defaultConnectionScope } from "../connection-scope";
import ConnectionScopePicker from "./ConnectionScopePicker";
import MCPTurnOnNotice from "./MCPTurnOnNotice";
import { PageLink } from "../../components/frame";

// Whether a credential label already starts with the app's name: "Pinecone
// API key" for Pinecone, "Mistral API key" for Mistral AI, "Recall MCP API
// key" for Recall.ai.
function appPrefixInLabel(label, appName) {
  if (!label || !appName) return null;
  const name = appName.trim().toLowerCase();
  const first = name.split(/\s+/)[0];
  const bare = first.replace(/\.(?:com|ai|io|dev|app|so|co)$/, "");
  const text = label.trim().toLowerCase();
  return [name, first, bare].find(
    (prefix) =>
      prefix &&
      text.startsWith(prefix) &&
      (text.length === prefix.length || /[\s-]/.test(text[prefix.length])),
  );
}

// "API key" stays as written; "Personal access token" reads mid-sentence; a
// label that names the app, or opens on a name ("SonarQube user token"),
// stays as written.
function keyNoun(label, appName) {
  if (!label) return "key";
  if (appPrefixInLabel(label, appName)) return label;
  return /^[A-Z][a-z]*(?:[\s-]|$)/.test(label)
    ? label.charAt(0).toLowerCase() + label.slice(1)
    : label;
}

// The key named once with its app: "Acme Docs API key", "Pinecone API key"
// (never "Pinecone pinecone API key").
function keyPhrase(appName, label) {
  return appPrefixInLabel(label, appName)
    ? label.trim()
    : `${appName} ${keyNoun(label, appName)}`;
}

function choicePlacement(provider) {
  const { credential } = provider;
  if (needsKey(credential)) return "One shared key for the organization";
  if (isSignInCredential(credential) && accountModes(provider).length > 1) {
    return "Each person's own account or one shared account";
  }
  return placementText(credential);
}

function methodChoices(providers, defaultProvider) {
  const cards = choicesInOrder(providers, defaultProvider);
  const labels = cards.map(
    (card) => `${authLabel(card.credential)} · ${choicePlacement(card)}`,
  );
  return cards.map((card, index) => {
    const base = labels[index];
    if (labels.indexOf(base) === labels.lastIndexOf(base))
      return { card, label: base };
    const ordinal = labels
      .slice(0, index + 1)
      .filter((label) => label === base).length;
    return {
      card,
      label: `${authLabel(card.credential)} option ${ordinal} · ${choicePlacement(card)}`,
    };
  });
}

function serviceFieldIssue(issue) {
  if (issue === "Required.") return "Enter a value.";
  if (issue.startsWith("Use printable"))
    return "Use up to 253 printable characters without spaces.";
  return "Enter a value in the format described above.";
}

function credentialNoun(label, appName) {
  const appPrefix = appPrefixInLabel(label, appName);
  const noun = appPrefix
    ? label
        .trim()
        .slice(appPrefix.length)
        .replace(/^[\s-]+/, "")
    : label;
  return keyNoun(noun);
}

const ECHO_HELP_URL = "https://mcp.e2e-public.test:8443/help/api-key";
const GITHUB_PAT_URL =
  "https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens";
const PROVIDER_KEY_HELP = {
  "airtable/pat":
    "Use an Airtable personal access token. Follow Airtable's scope instructions, or grant fewer scopes for narrower access.",
  "exa/api-key": "Calls use your Exa team's plan and limits.",
  "github/remote-pat":
    "You're pasting a GitHub personal access token. Grant only the permissions the agent needs.",
  "linear/api-key":
    "A Linear API key with only the Read permission gives read-only access.",
  "resend/api-key":
    "Create a key on Resend's API Keys page. Sending-access keys can send email; full-access keys can manage other resources. Choose only the permissions your agent needs.",
  "stripe/agent-key":
    "Use a Stripe agent API key, not another secret or restricted key.",
};
const VAULT_NOTE =
  "We store the key in the vault and never show it again after it is saved.";
const UNREAD_SWITCH =
  "If connectors are off, connecting this app turns them on.";
const WAITING_SWITCH = "Checking whether connectors are on…";
const KEY_NOT_CONFIRMED = READINESS_LABELS[READINESS_STATUS.UNCONFIRMED];
const KEY_SAVE_UNKNOWN = "We could not confirm whether the key was saved";
const KEY_READBACK_MISSING =
  "The key was saved. Check the connection before trying again.";
const KEY_FORMAT = "Check that you pasted the required key without a prefix.";
const KEY_FOCUS = {
  outline: "2px solid var(--ds-border-focus, primary.main)",
  outlineOffset: "2px",
};
const KEY_PRIMARY_SX = {
  minHeight: 44,
  whiteSpace: "normal",
  bgcolor: "var(--ds-action-primary-bg)",
  color: "var(--ds-action-primary-fg)",
  "&:hover": { bgcolor: "var(--ds-action-primary-bg-hover)" },
  "&.Mui-focusVisible": KEY_FOCUS,
  "&.Mui-disabled": {
    bgcolor: "var(--ds-bg-muted)",
    color: "var(--ds-fg-secondary)",
  },
};
const KEY_FIELD_SX = {
  "& .MuiOutlinedInput-root": {
    minHeight: 44,
    "& .MuiOutlinedInput-notchedOutline": {
      borderColor: "var(--ds-icon-default)",
    },
    "&:hover .MuiOutlinedInput-notchedOutline": {
      borderColor: "var(--ds-icon-default)",
    },
    "&.Mui-error .MuiOutlinedInput-notchedOutline": {
      borderColor: "var(--ds-status-danger-fg)",
    },
    "&.Mui-focused": KEY_FOCUS,
    "&.Mui-focused:not(.Mui-error) .MuiOutlinedInput-notchedOutline": {
      borderColor: "var(--ds-icon-default)",
    },
    "& input::placeholder": { color: "var(--ds-fg-secondary)", opacity: 1 },
  },
  "& .MuiFormHelperText-root": { mx: 0, color: "text.secondary" },
  "& .MuiFormHelperText-root.Mui-error": {
    color: "var(--ds-status-danger-fg)",
  },
};
const FORM_LABEL_SX = {
  typography: "s2",
  fontWeight: 500,
  "&&, &&.Mui-focused": { color: "text.primary" },
};
const HELP_LINK_SX = {
  display: "inline-flex",
  alignItems: "center",
  minHeight: 44,
  gap: 0.5,
  "&:focus-visible": KEY_FOCUS,
};

function keyTransport(credential) {
  if (
    credential.in === "url_variable" ||
    credential.kind === "bearer" ||
    (credential.in === "query" && credential.name) ||
    ((!credential.in || credential.in === "header") &&
      (credential.header_name || credential.name))
  ) {
    return placementText(credential);
  }
  return null;
}

function KeyHelp({ id, provider, app }) {
  const { credential } = provider;
  const appName = app.name;
  const phrase = keyPhrase(appName, credential.label);
  const source = `${app.id}/${provider.id}`;
  const echo = source === "e2e-echo/key";
  const helpLink = credentialHelpLink(app, credential);
  const direct =
    echo && credential.help_url === ECHO_HELP_URL
      ? ECHO_HELP_URL
      : source === "github/remote-pat" && credential.help_url === GITHUB_PAT_URL
        ? GITHUB_PAT_URL
        : null;
  const docsUrl = helpLink?.isDocs ? helpLink.url : null;
  const url = direct || (!echo && docsUrl);
  const linkLabel = direct
    ? `Get or replace your ${phrase}`
    : `Read ${appName}${appName.endsWith("s") ? "'" : "'s"} MCP docs`;
  const transport = keyTransport(credential);
  const authored =
    PROVIDER_KEY_HELP[source] ||
    (typeof credential.help === "string" ? credential.help.trim() : "");
  const helpText =
    authored ||
    (!direct &&
      !echo &&
      `In your ${appName} account, find the ${credentialNoun(credential.label, appName)} and paste it here.`);
  const helpAlreadySaysTransport =
    transport && authored.toLowerCase().includes(transport.toLowerCase());
  const instructionsId = useId();
  const [instructions, setInstructions] = useState(false);
  return (
    <Box sx={{ mt: 0.75, display: "flex", flexDirection: "column", gap: 0.5 }}>
      <Box
        id={id}
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "flex-start",
        }}
      >
        {url && (
          <PageLink
            color="text.link"
            href={url}
            aria-label={`${linkLabel} (opens in a new tab)`}
            sx={HELP_LINK_SX}
          >
            {linkLabel}
          </PageLink>
        )}
        {echo && !direct && (
          <>
            <Button
              type="button"
              variant="outlined"
              size="small"
              aria-expanded={instructions}
              aria-controls={instructionsId}
              onClick={() => setInstructions((shown) => !shown)}
              sx={{
                textAlign: "left",
                px: 0,
                "&.Mui-focusVisible": KEY_FOCUS,
              }}
            >
              Show E2E Echo API-key instructions
            </Button>
            <Box id={instructionsId} hidden={!instructions}>
              <Typography component="h3" typography="s2">
                E2E Echo API key
              </Typography>
              <Typography typography="s2" color="text.secondary">
                Use the fixture&apos;s test key. If it&apos;s refused, ask the
                fixture owner for the current one.
              </Typography>
            </Box>
          </>
        )}
        {helpText && (
          <Typography typography="s2" color="text.secondary">
            {helpText}
          </Typography>
        )}
      </Box>
      {transport && !helpAlreadySaysTransport && (
        <Box
          component="details"
          sx={{ color: "text.secondary", typography: "s2" }}
        >
          <Box
            component="summary"
            sx={{
              py: 1.5,
              minHeight: 44,
              cursor: "pointer",
              "&:focus-visible": KEY_FOCUS,
            }}
          >
            Key details
          </Box>
          <Typography typography="s2" color="text.secondary">
            {transport}
          </Typography>
        </Box>
      )}
    </Box>
  );
}

KeyHelp.propTypes = {
  id: PropTypes.string.isRequired,
  provider: PropTypes.object.isRequired,
  app: PropTypes.object.isRequired,
};

function restRuntimeRefusal(error) {
  const code = error?.code || error?.response?.data?.code;
  if (code === "connector_kind_not_served") {
    return heldReason({ unavailable_reason: "rest_runtime_not_configured" });
  }
  return null;
}

// The sentence for an add that could not list the app's tools; null for any
// other error.
function notListedText(error, appName) {
  switch (error?.code || error?.response?.data?.code) {
    case "connector_tool_listing_failed":
      return `${appName} could not list its tools. Try connecting again.`;
    case "gateway_unreachable":
      return "The gateway could not be reached. Try connecting again.";
    default:
      return null;
  }
}

function keyWriteFailure(error, appName) {
  if (turnOnRefusal(error))
    return { state: "blocked", text: "An admin must turn connectors on." };
  if (
    [401, 403].includes(error?.statusCode) ||
    ["permission_denied", "mcp_feature_disabled"].includes(error?.code)
  ) {
    return {
      state: "blocked",
      text: "An Owner or Admin can change this connection.",
    };
  }
  const runtimeRefusal = restRuntimeRefusal(error);
  if (runtimeRefusal) {
    return { state: "blocked", text: runtimeRefusal };
  }
  const notListed = notListedText(error, appName);
  if (notListed) {
    return { state: "retry", text: notListed };
  }
  switch (error?.code || error?.response?.data?.code) {
    case "connector_credential_rejected":
      return { state: "refused" };
    case "connector_credential_invalid":
    case "invalid_mcp_credential":
      return { state: "format" };
    case "connector_tool_listing_not_supported":
      return {
        state: "blocked",
        text: `${appName} does not offer a tool list this catalog can use.`,
      };
    case "connector_already_added":
      return { state: "duplicate" };
    case "url_variable_invalid":
      return {
        state: "retry",
        text: "Check the service fields and try again.",
      };
    case "connector_part_value_host_refused":
    case "connector_part_value_invalid":
    case "connector_part_value_missing":
      return {
        state: "retry",
        text:
          typeof error?.message === "string" && error.message
            ? error.message
            : "Check the tenant URL field and try again.",
      };
    default:
      if (error?.statusCode === 429) {
        return {
          state: "retry",
          text: "Too many connection attempts. Wait a moment and try again.",
        };
      }
      if (!error?.statusCode || error.statusCode >= 500)
        return { state: "unknown" };
      return { state: "retry", text: "The server refused the request." };
  }
}

function scopedCatalogQueries(client, gatewayId, orgId) {
  return client.getQueryCache().findAll({
    queryKey: CATALOG_QUERY_KEY,
    type: "active",
    predicate: (query) =>
      query.queryKey[1] === gatewayId &&
      (query.queryKey[5] ?? null) === (orgId ?? null),
  });
}

function savedKeyRow(catalog, appId, providerId, receipt) {
  return catalog?.apps
    ?.find((row) => row.id === appId)
    ?.servers?.some(
      (row) =>
        row.provider === providerId &&
        row.server_id === receipt.serverId &&
        (!receipt.catalogRef || row.catalog_ref === receipt.catalogRef) &&
        row.connected === true,
    );
}

async function checkSavedSetup(client, gatewayId, orgId) {
  const catalogs = scopedCatalogQueries(client, gatewayId, orgId);
  if (catalogs.length !== 1) return null;
  const keys = [catalogs[0].queryKey, [GATEWAY_CONFIG_QUERY_KEY, gatewayId]];
  if (!client.getQueryState(keys[1])) return null;
  await Promise.all(
    keys.map((queryKey) => client.cancelQueries({ queryKey, exact: true })),
  );
  const reads = await Promise.allSettled(
    keys.map((queryKey) =>
      client.fetchQuery({ queryKey, staleTime: 0, retry: false }),
    ),
  );
  if (reads.some((read) => read.status !== "fulfilled")) return null;
  return reads[0].value;
}

// Only methods that send no key use the server's existing notice.
function messageOf(error) {
  return (
    (typeof error?.message === "string" && error.message) ||
    (typeof error?.detail === "string" && error.detail) ||
    "Something went wrong. Try again."
  );
}

function warnSignInIfNotSynced(result, name) {
  if (result?.gateway_synced === false) {
    notify(
      `${name} is added, but agents may not see it for a moment while the gateway catches up.`,
      { variant: "warning" },
    );
  }
}

// Connect one app. With no server yet ("add"): pick a provider when there
// are several, fill its URL variables and its key, then add it from the
// catalog with the key in one request (the add lists the provider's
// tools with it and stores it in the vault in the same write, or adds
// nothing). With a server that has no key ("key"): store the key only. The
// key field is uncontrolled: React only knows whether it is blank. The key
// itself stays in the field until submit and is cleared before sending. A
// provider-refused key is restored (masked) so the user can correct it.
//
// A sign-in provider takes no key: pick the account mode when the catalog
// offers both, then the add sends no credential, and the browser goes to the
// sign-in URL its answer names (connect-flow.js). With no such URL the app
// is added, and its drawer offers the sign-in the API names for it.
//
// The drawer owns which provider is picked (`provider`, changed through
// `onProvider`): with a server, only the provider it was added with; it is
// never swapped for another one. A provider configured as an MCP OAuth app
// is not added here (the API refuses it with oauth_configuration_required):
// with one picked, the form keeps only the provider choice, and the drawer
// shows that provider's OAuth app configuration.
//
// While connectors are off for the organization (`mcp`, the drawer's read of
// its saved setting), an add turns them on: the button reads "Connect and
// turn on connectors" (the page banner says connectors are off, so the form
// adds no line of its own). The add waits while the setting loads; when it
// cannot be read, the button keeps "Connect" and the line above it says a
// connect turns connectors on if they are off. Storing a key alone never
// changes the switch.
export default function ConnectForm({
  gatewayId,
  app,
  provider,
  providers,
  onProvider,
  server,
  held = false,
  credentialScope,
  mcp,
  onDirtyChange,
  onDone,
}) {
  const step = server ? "key" : "add";
  const client = useQueryClient();
  const { currentOrganizationId: orgId } = useOrganization();
  const attempts = keyAttemptsFor(client);
  const providerId = provider?.id;
  const serverId = server?.server_id;
  const catalogRef = server?.catalog_ref;
  const method = { orgId, gatewayId, appId: app.id, providerId };
  const scope = keyAttemptScope({ ...method, serverId, catalogRef });
  const attempt = useSyncExternalStore(attempts.subscribe, () =>
    attempts.read(scope),
  );
  const [values, setValues] = useState({});
  const [partValues, setPartValues] = useState({});
  const [partTouched, setPartTouched] = useState({});
  const [chosenMode, setChosenMode] = useState(null);
  const smartDefaultScope = defaultConnectionScope(app?.id);
  const [connectionScope, setConnectionScope] = useState(smartDefaultScope);
  const [scopeTouched, setScopeTouched] = useState(false);
  const [keyIssue, setKeyIssue] = useState(null);
  const [hasKey, setHasKey] = useState(false);
  const [keyDraft, setKeyDraft] = useState(false);
  const [error, setError] = useState(null);
  const [blocked, setBlocked] = useState(false);
  const keyRef = useRef(null);
  // A two-part key (Higgsfield's Key ID + Key Secret) keeps one field per part.
  const partRefs = useRef({});
  const refusedParts = useRef(null);
  const refusedValue = useRef(null);
  const restoreRefusal = useRef(false);
  const activeForm = useRef(null);

  useLayoutEffect(() => {
    activeForm.current = {};
    refusedValue.current = null;
    restoreRefusal.current = false;
    if (keyRef.current) keyRef.current.value = "";
    Object.values(partRefs.current).forEach((node) => {
      if (node) node.value = "";
    });
    refusedParts.current = null;
    setHasKey(false);
    setKeyIssue(null);
    setKeyDraft(false);
    setError(null);
    setBlocked(false);
    setValues({});
    setPartValues({});
    setPartTouched({});
    setChosenMode(null);
    setConnectionScope(defaultConnectionScope(app?.id));
    setScopeTouched(false);
    return () => {
      activeForm.current = null;
      refusedValue.current = null;
      restoreRefusal.current = false;
    };
  }, [scope, credentialScope, held, app?.id]);

  const takesKey = needsKey(provider?.credential);
  const keyParts = secretParts(provider);
  const multiKey = takesKey && keyParts.length > 1;
  const keyWasStored = (result) =>
    step === "add"
      ? result?.app === app.id &&
        result?.credential?.connected === true &&
        (!result.provider || result.provider === providerId)
      : result?.server_id === serverId && result?.has_value === true;
  const recordUnconfirmed = (result) => {
    if (!keyWasStored(result) || result.gateway_synced === true) return;
    attempts.write(scope, {
      ...method,
      state: "unconfirmed",
      serverId: step === "add" ? result.server_id : serverId,
      catalogRef: step === "add" ? result.catalog_ref : catalogRef,
    });
  };
  const onKeyResult = takesKey ? recordUnconfirmed : undefined;
  const { add, isPending: adding } = useAddConnector(gatewayId, onKeyResult);
  const { store, isPending: storing } = useStoreConnectorKey(
    gatewayId,
    onKeyResult,
  );
  const { start, pending: starting } = useStartConnect();
  const writing = attempt?.state === "writing";
  const pending = adding || storing || Boolean(starting) || writing;
  const registrationRequired =
    provider?.connect?.state === "registration_required";
  const lockInputs = pending || held || blocked || registrationRequired;
  useLayoutEffect(() => {
    // The hook's pending update can commit after the attempt is cleared.
    // Wait until the input is enabled before restoring the key and focus.
    if (!lockInputs && !attempt && restoreRefusal.current && multiKey) {
      restoreRefusal.current = false;
      const held = refusedParts.current || {};
      let first = null;
      for (const part of keyParts) {
        const node = partRefs.current[part.name];
        if (!node) continue;
        node.value = held[part.name] ?? "";
        first = first || node;
      }
      if (first) first.focus();
    } else if (
      !lockInputs &&
      !attempt &&
      restoreRefusal.current &&
      keyRef.current
    ) {
      restoreRefusal.current = false;
      keyRef.current.value = refusedValue.current ?? "";
      keyRef.current.focus();
    }
    // keyParts is derived from the provider; multiKey stands for it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lockInputs, attempt, keyIssue, multiKey]);
  const choiceLabel = useId();
  const modesLabel = useId();
  const noticeId = useId();
  const keyFieldId = useId();
  const keyHelpId = useId();
  const vaultId = useId();
  useReportConnectorDraft(
    onDirtyChange,
    !held &&
      !blocked &&
      !attempt &&
      takesKey &&
      (keyDraft ||
        Object.values(values).some((value) => value !== "") ||
        Object.values(partValues).some((value) => value !== "")),
  );

  if (!provider) return null;
  const oauthApp = provider.connect?.configure_oauth === true;
  const credential = provider.credential;
  const turnsOn = step === "add" && mcp?.state === "off";
  const waiting = step === "add" && waitsForMCPSwitch(mcp);
  const refusedText = `${app.name} did not accept this ${credentialNoun(credential?.label, app.name)}. Enter a different key to try again.`;
  const keyMessage =
    keyIssue ||
    (!hasKey && !pending
      ? multiKey
        ? `Enter the ${keyParts.map((part) => part.label || part.name).join(" and ")} to ${step === "add" ? "connect" : "save it"}.`
        : step === "add"
          ? "Enter the API key to connect."
          : "Enter the API key to save it."
      : undefined);
  const signIn = isSignInCredential(credential);
  const isManaged =
    isManagedVendorCredential(credential) && isManagedVendorReady(provider);
  const isUnreadyManaged =
    isManagedVendorCredential(credential) && !isManagedVendorReady(provider);
  const managedProvider =
    step === "add"
      ? providers.find(
          (item) =>
            isManagedVendorCredential(item?.credential) &&
            isManagedVendorReady(item),
        ) || null
      : null;
  const oauthProvider =
    step === "add"
      ? providers.find((item) => isSignInCredential(item?.credential)) || null
      : null;
  const byoApiKeyProvider =
    step === "add"
      ? providers.find((item) => needsKey(item?.credential)) || null
      : null;
  const isManagedDualMode =
    step === "add" &&
    Boolean(managedProvider && byoApiKeyProvider) &&
    providers.length === 2;
  const isOAuthDualMode =
    step === "add" &&
    Boolean(oauthProvider && byoApiKeyProvider) &&
    !managedProvider &&
    providers.length === 2 &&
    (hasStructuredAuthCapabilities(app) ||
      app?.default_provider === oauthProvider.id);
  const modes = signIn ? accountModes(provider) : [];
  const mode = modes.find((m) => m.id === chosenMode) || modes[0] || null;
  const variableIssues =
    step === "add" ? urlVariableProblems(provider, values) : {};
  const custParts = step === "add" ? customerParts(provider) : [];
  const partIssues =
    step === "add" && custParts.length > 0
      ? partValueProblems(provider, partValues)
      : {};
  const unresolved = attempt && !writing;
  const invalidKey = takesKey && (!hasKey || Boolean(keyIssue));

  const checkConnection = async () => {
    if (!unresolved || attempts.read(scope) !== attempt || attempt.checking)
      return;
    const checking = { ...attempt, checking: true, checkFailed: false };
    attempts.write(scope, checking);
    let catalog;
    try {
      catalog = await checkSavedSetup(client, gatewayId, orgId);
    } catch {
      catalog = null;
    }
    if (attempts.read(scope) !== checking) return;
    const appRow = catalog?.apps?.find((row) => row.id === app.id);
    const matching = appRow?.servers?.some(
      (row) => row.provider === providerId,
    );
    // Inventory can settle whether the add exists, not whether a repair was
    // applied. In particular an unchanged row cannot resolve a lost repair.
    if (
      catalog &&
      (attempt.state === "awaiting_readback"
        ? savedKeyRow(catalog, app.id, providerId, attempt)
        : step === "add" &&
          (matching ||
            (attempt.state === "unknown" &&
              (appRow?.servers?.length ?? 0) === 0)))
    ) {
      attempts.write(scope, null);
      return;
    }
    attempts.write(scope, { ...attempt, checkFailed: !catalog });
  };

  const submit = async (event) => {
    event.preventDefault();
    if (lockInputs || waiting || attempts.read(scope)) return;
    const heldParts = {};
    if (multiKey) {
      for (const part of keyParts) {
        heldParts[part.name] = partRefs.current[part.name]?.value ?? "";
      }
    }
    const typed = !takesKey
      ? ""
      : multiKey
        ? keyParts.map((part) => heldParts[part.name]).join(":")
        : keyRef.current?.value ?? "";
    const partIssue = multiKey
      ? Object.values(heldParts)
          .map((value) => (value.trim() ? keyProblem(value) : "Required."))
          .find(Boolean)
      : null;
    if (
      takesKey &&
      (keyIssue ||
        partIssue ||
        typed === refusedValue.current ||
        keyProblem(typed))
    )
      return;
    if (Object.keys(variableIssues).length) return;
    if (Object.keys(partIssues).length) {
      setPartTouched((current) => ({
        ...current,
        ...Object.fromEntries(custParts.map((part) => [part.name, true])),
      }));
      return;
    }
    if (isUnreadyManaged) return;
    setError(null);
    const mounted = activeForm.current;
    if (!mounted) return;
    const isCurrent = () => activeForm.current === mounted;
    const writingAttempt = { state: "writing" };
    if (takesKey) {
      // Acquire the lock synchronously, before the first await or re-render;
      // keep it through the hook's readback and across a drawer remount.
      attempts.write(scope, writingAttempt);
      refusedParts.current = multiKey ? heldParts : null;
      if (keyRef.current) keyRef.current.value = "";
      Object.values(partRefs.current).forEach((node) => {
        if (node) node.value = "";
      });
      setHasKey(false);
      setKeyIssue(null);
      setKeyDraft(false);
    }

    let result;
    try {
      result =
        step === "add"
          ? await add(
              app.id,
              addRequestBody(
                provider,
                values,
                multiKey ? "" : typed,
                mode?.id || null,
                partValues,
                multiKey ? heldParts : {},
                scopeTouched ? { connectionScope } : null,
              ),
            )
          : await store(serverId, credential, typed);
    } catch (err) {
      if (!takesKey) {
        if (isCurrent()) {
          const runtimeRefusal = restRuntimeRefusal(err);
          if (runtimeRefusal) {
            setBlocked(true);
            setError(runtimeRefusal);
            return;
          }
          const notListed =
            (isManaged || isUnreadyManaged) && notListedText(err, app.name);
          const managedFailure =
            (isManaged || isUnreadyManaged) &&
            (err?.code === "connector_credential_rejected" ||
              err?.code === "vendor_key_not_configured" ||
              err?.code === "managed_vendor_key_not_configured" ||
              err?.statusCode === 502 ||
              err?.statusCode === 503 ||
              err?.statusCode === 409)
              ? byoApiKeyProvider
                ? "This managed connector is not available on this deployment. Try connecting with your own API key instead."
                : "This managed connector is not available on this deployment."
              : null;
          setError(
            turnOnRefusal(err) || notListed || managedFailure || messageOf(err),
          );
        }
        return;
      }
      if (attempts.read(scope) !== writingAttempt) return;
      const failure = keyWriteFailure(err, app.name);
      const unresolvedFailure =
        failure.state === "unknown" || failure.state === "duplicate";
      if (isCurrent() && !unresolvedFailure) {
        if (failure.state === "refused") {
          refusedValue.current = typed;
          restoreRefusal.current = true;
          setHasKey(true);
          setKeyDraft(true);
          setKeyIssue(refusedText);
        } else if (failure.state === "format") {
          setKeyIssue(KEY_FORMAT);
        } else {
          if (failure.state === "blocked") {
            refusedValue.current = null;
            setBlocked(true);
            setValues({});
          }
          setError(failure.text);
        }
      }
      attempts.write(
        scope,
        unresolvedFailure ? { state: failure.state } : null,
      );
      return;
    }

    if (takesKey) {
      if (isCurrent()) {
        refusedValue.current = null;
        setValues({});
        setPartValues({});
        setPartTouched({});
      }
      // A receipt recorded before the refresh may already be rendered or
      // have been cleared by a confirmed removal. Don't replace it here.
      if (attempts.read(scope) !== writingAttempt) return;
      let receipt = null;
      if (!keyWasStored(result)) receipt = { state: "unknown" };
      else if (result.gateway_synced !== true) {
        recordUnconfirmed(result);
        return;
      } else {
        const expected = {
          state: "awaiting_readback",
          serverId: step === "add" ? result.server_id : serverId,
          catalogRef: step === "add" ? result.catalog_ref : catalogRef,
        };
        // Check only storage readback here. The shared readiness model owns
        // whether the current row and saved switch can prove gateway use.
        const [catalogQuery] = scopedCatalogQueries(client, gatewayId, orgId);
        const read = catalogQuery?.state;
        if (
          read &&
          (read.status !== "success" ||
            read.isInvalidated ||
            read.fetchStatus !== "idle" ||
            !savedKeyRow(read.data, app.id, providerId, expected))
        ) {
          receipt = expected;
        }
      }
      attempts.write(scope, receipt);
      return;
    }

    if (!isCurrent()) return;
    if (signIn) {
      warnSignInIfNotSynced(result, app.name);
      if (result?.start_url) {
        try {
          await start(result);
        } catch (err) {
          if (isCurrent()) setError(messageOf(err));
        }
        return;
      }
      const target = connectTarget(result?.connect_url);
      if (target) openSignIn(target);
    }
  };

  const choice =
    step === "add" && providers.length > 1 ? (
      isManagedDualMode ? null : isOAuthDualMode ? (
        <Box data-testid="connect-mode-selector">
          <FormLabel
            id={choiceLabel}
            sx={{ ...FORM_LABEL_SX, display: "block", mb: 0.75 }}
          >
            Authentication method
          </FormLabel>
          <ToggleButtonGroup
            exclusive
            fullWidth
            size="small"
            aria-labelledby={choiceLabel}
            value={provider.id}
            onChange={(_, nextId) => {
              if (!nextId || lockInputs || attempts.read(scope)) return;
              onProvider(nextId);
            }}
          >
            <ToggleButton
              value={oauthProvider.id}
              disabled={lockInputs || Boolean(attempt)}
              data-testid="connect-mode-oauth"
            >
              {isOneClickOAuthProvider(oauthProvider)
                ? "1-click OAuth (recommended)"
                : "Bring your own OAuth app"}
            </ToggleButton>
            <ToggleButton
              value={byoApiKeyProvider.id}
              disabled={lockInputs || Boolean(attempt)}
              data-testid="connect-mode-apikey"
            >
              API key or token
            </ToggleButton>
          </ToggleButtonGroup>
        </Box>
      ) : (
        <Box>
          <FormLabel id={choiceLabel} sx={FORM_LABEL_SX}>
            Connect with
          </FormLabel>
          <RadioGroup
            aria-labelledby={choiceLabel}
            value={provider.id}
            onChange={(event) => {
              if (lockInputs || attempts.read(scope)) return;
              onProvider(event.target.value);
            }}
          >
            {methodChoices(providers, app.default_provider).map(
              ({ card, label }) => (
                <FormControlLabel
                  key={card.id}
                  value={card.id}
                  disabled={lockInputs || Boolean(attempt)}
                  control={<Radio size="small" />}
                  label={label}
                />
              ),
            )}
          </RadioGroup>
        </Box>
      )
    ) : null;

  if (oauthApp) return choice || null;

  if (unresolved) {
    if (attempt.state === "unconfirmed") {
      return (
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            alignItems: "flex-start",
            gap: 1.5,
          }}
        >
          {attempt.dismissed ? (
            <Typography typography="s2">{KEY_NOT_CONFIRMED}</Typography>
          ) : (
            <>
              <Alert severity="warning">
                <Typography component="h3" typography="s1">
                  {KEY_NOT_CONFIRMED}
                </Typography>
                {KEY_SAVED_UNCHECKED}
              </Alert>
              <Button
                variant="contained"
                color="primary"
                sx={KEY_PRIMARY_SX}
                onClick={() => {
                  attempts.write(scope, { ...attempt, dismissed: true });
                  onDone?.();
                }}
              >
                Done
              </Button>
            </>
          )}
        </Box>
      );
    }
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "flex-start",
          gap: 1.5,
        }}
      >
        <Alert severity="warning">
          {attempt.state === "duplicate" ? (
            `${app.name} may already be added. Check the connection before trying again.`
          ) : attempt.state === "awaiting_readback" ? (
            KEY_READBACK_MISSING
          ) : (
            <>
              <Typography component="h3" typography="s1">
                {KEY_SAVE_UNKNOWN}
              </Typography>
              Check the saved setup before trying again.
            </>
          )}
        </Alert>
        {attempt.checkFailed && (
          <Alert severity="error">The connection could not be checked.</Alert>
        )}
        <Button
          variant="contained"
          color="primary"
          sx={KEY_PRIMARY_SX}
          onClick={checkConnection}
          disabled={attempt.checking || held}
        >
          Check connection
        </Button>
      </Box>
    );
  }

  if (blocked) return <Alert severity="error">{error}</Alert>;

  return (
    <Box
      component="form"
      noValidate
      onSubmit={submit}
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      {choice}

      {step === "add" && (
        <ConnectionScopePicker
          value={connectionScope}
          defaultScope={smartDefaultScope}
          disabled={lockInputs || Boolean(attempt)}
          onChange={(nextScope) => {
            setConnectionScope(nextScope);
            setScopeTouched(true);
            if (signIn && modes.length > 1) {
              const targetMode =
                nextScope === CONNECTION_SCOPES.PERSONAL ? "user" : "agent";
              if (modes.some((item) => item.id === targetMode)) {
                setChosenMode(targetMode);
              }
            }
          }}
        />
      )}

      {step === "add" &&
        (provider.url_variables || []).map((variable) => (
          <TextField
            key={`${provider.id}-${variable.name}`}
            size="small"
            label={variable.name}
            value={values[variable.name] ?? ""}
            placeholder={variable.default ?? ""}
            disabled={lockInputs}
            onChange={(event) => {
              const value = event.target.value;
              setValues((current) => ({ ...current, [variable.name]: value }));
            }}
            error={Boolean(
              variableIssues[variable.name] &&
                (hasKey || values[variable.name]),
            )}
            helperText={
              <>
                {variable.default != null
                  ? `${variable.description} Leave empty for ${variable.default}.`
                  : variable.description}
                {(hasKey || values[variable.name]) &&
                  variableIssues[variable.name] && (
                    <Box component="span" sx={{ display: "block" }}>
                      {serviceFieldIssue(variableIssues[variable.name])}
                    </Box>
                  )}
              </>
            }
            inputProps={{ spellCheck: false, autoCapitalize: "off" }}
          />
        ))}

      {step === "add" &&
        custParts.map((part) => {
          const choices = partChoices(part);
          const partVal = partValues[part.name] ?? "";
          const issue = partIssues[part.name];
          const showIssue = Boolean(
            issue && (partTouched[part.name] || hasKey || partVal !== ""),
          );
          const fieldId = `${keyFieldId}-part-${part.name}`;
          const partLabel = part.label || part.name;
          if (choices) {
            return (
              <Box
                key={`${provider.id}-part-${part.name}`}
                data-testid={`connect-part-${part.name}`}
              >
                <FormLabel id={fieldId} sx={FORM_LABEL_SX}>
                  {partLabel}
                </FormLabel>
                <RadioGroup
                  aria-labelledby={fieldId}
                  value={partVal}
                  onChange={(event) => {
                    const next = event.target.value;
                    setPartValues((current) => ({
                      ...current,
                      [part.name]: next,
                    }));
                    setPartTouched((current) => ({
                      ...current,
                      [part.name]: true,
                    }));
                  }}
                >
                  {choices.map((option) => (
                    <FormControlLabel
                      key={option.value}
                      value={option.value}
                      disabled={lockInputs}
                      control={<Radio size="small" />}
                      label={option.label}
                    />
                  ))}
                </RadioGroup>
                {part.help && (
                  <Typography typography="s2" color="text.secondary">
                    {part.help}
                  </Typography>
                )}
                {showIssue && (
                  <Typography role="alert" typography="s2" color="error.main">
                    {issue}
                  </Typography>
                )}
              </Box>
            );
          }
          return (
            <Box key={`${provider.id}-part-${part.name}`}>
              <FormLabel
                htmlFor={fieldId}
                sx={{ ...FORM_LABEL_SX, display: "block", mb: 0.5 }}
              >
                {partLabel}
              </FormLabel>
              <TextField
                id={fieldId}
                name={part.name}
                fullWidth
                size="small"
                type={part.kind === "host_selector" ? "url" : "text"}
                value={partVal}
                placeholder={part.placeholder || ""}
                disabled={lockInputs}
                onChange={(event) => {
                  const next = event.target.value;
                  setPartValues((current) => ({
                    ...current,
                    [part.name]: next,
                  }));
                  setPartTouched((current) => ({
                    ...current,
                    [part.name]: true,
                  }));
                }}
                onBlur={() =>
                  setPartTouched((current) => ({
                    ...current,
                    [part.name]: true,
                  }))
                }
                sx={KEY_FIELD_SX}
                error={showIssue}
                helperText={
                  showIssue
                    ? issue
                    : part.help ||
                      (part.kind === "host_selector" && part.hosts?.length
                        ? `HTTPS address under ${part.hosts.join(" or ")}.`
                        : undefined)
                }
                FormHelperTextProps={showIssue ? { role: "alert" } : undefined}
                inputProps={{
                  "data-testid": `connect-part-${part.name}`,
                  spellCheck: false,
                  autoCapitalize: "off",
                }}
              />
            </Box>
          );
        })}

      {signIn && modes.length > 1 && (
        <Box>
          <FormLabel id={modesLabel} sx={FORM_LABEL_SX}>
            Accounts
          </FormLabel>
          <RadioGroup
            aria-labelledby={modesLabel}
            value={mode.id}
            onChange={(event) => setChosenMode(event.target.value)}
          >
            {modes.map((option) => (
              <FormControlLabel
                key={option.id}
                value={option.id}
                control={<Radio size="small" />}
                label={option.label}
              />
            ))}
          </RadioGroup>
        </Box>
      )}

      {isUnreadyManaged ? (
        <Alert severity="info" data-testid="managed-unavailable-panel">
          {`Future AGI platform-managed credentials for ${app.name} are not configured on this deployment.`}
          {byoApiKeyProvider ? " Connect using your own API key instead." : ""}
        </Alert>
      ) : isManaged ? (
        <Box
          data-testid="managed-instant-panel"
          sx={{
            p: 1.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1.5,
            bgcolor: "background.paper",
            display: "flex",
            flexDirection: "column",
            alignItems: "flex-start",
            gap: 1,
          }}
        >
          <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
            <Chip
              size="small"
              color="info"
              variant="outlined"
              icon={<Iconify icon="solar:bolt-linear" width={13} />}
              label="No API key needed · Managed MCP"
            />
            {(() => {
              const pricing = resolveManagedPricing(app, provider);
              const priceLabel =
                formatManagedPrice(pricing) || MANAGED_PRICE_UNAVAILABLE_LABEL;
              return (
                <>
                  <Chip
                    size="small"
                    variant="outlined"
                    data-testid="managed-price-badge"
                    label={priceLabel}
                  />
                  {pricing?.free_on_failure && (
                    <Chip
                      size="small"
                      color="success"
                      variant="outlined"
                      data-testid="managed-free-on-failure-badge"
                      label="Free on failure"
                    />
                  )}
                </>
              );
            })()}
          </Stack>
          <Typography typography="s2" color="text.secondary">
            {credential?.help?.trim() ||
              `Managed by Future AGI. Enable ${app.name} in one click without bringing your own API key.`}
          </Typography>
        </Box>
      ) : signIn ? (
        modes.length === 1 && (
          <Typography typography="s2" color="text.secondary">
            {mode.label}
          </Typography>
        )
      ) : takesKey ? (
        <Box>
          <Typography
            id={vaultId}
            typography="s2"
            color="text.secondary"
            sx={{ mb: 1 }}
          >
            {VAULT_NOTE}
          </Typography>
          {multiKey ? (
            <Stack spacing={1.5} data-testid="connect-key-parts">
              {keyParts.map((part, index) => {
                const fieldId = `${keyFieldId}-${part.name}`;
                const last = index === keyParts.length - 1;
                const label = part.label || part.name;
                return (
                  <Box key={`${scope}-${part.name}`}>
                    <FormLabel
                      htmlFor={fieldId}
                      sx={{ ...FORM_LABEL_SX, display: "block", mb: 0.5 }}
                    >
                      {label}
                    </FormLabel>
                    <TextField
                      id={fieldId}
                      name={part.name}
                      fullWidth
                      size="small"
                      type="password"
                      placeholder={
                        part.placeholder || `Paste your ${app.name} ${label}`
                      }
                      inputRef={(node) => {
                        partRefs.current[part.name] = node;
                      }}
                      defaultValue=""
                      disabled={lockInputs}
                      onChange={(event) => {
                        const value = event.target.value;
                        const all = keyParts.map(
                          (p) => partRefs.current[p.name]?.value ?? "",
                        );
                        setHasKey(all.every((v) => Boolean(v.trim())));
                        setKeyDraft(all.some((v) => v !== ""));
                        setKeyIssue(
                          value.trim() && keyProblem(value)
                            ? keyProblem(value)
                            : null,
                        );
                      }}
                      autoComplete="new-password"
                      sx={KEY_FIELD_SX}
                      error={Boolean(keyIssue) && last}
                      helperText={last ? keyMessage : undefined}
                      FormHelperTextProps={
                        keyIssue ? { role: "alert" } : undefined
                      }
                      inputProps={{
                        spellCheck: false,
                        autoCapitalize: "off",
                        "aria-describedby": [keyHelpId, vaultId]
                          .filter(Boolean)
                          .join(" "),
                      }}
                    />
                  </Box>
                );
              })}
            </Stack>
          ) : (
            <>
              <FormLabel
                htmlFor={keyFieldId}
                sx={{ ...FORM_LABEL_SX, display: "block", mb: 0.5 }}
              >
                {authLabel(credential)}
              </FormLabel>
              <TextField
                key={scope}
                id={keyFieldId}
                fullWidth
                size="small"
                type="password"
                placeholder={`Paste your ${keyPhrase(app.name, credential.label)}`}
                inputRef={keyRef}
                defaultValue=""
                disabled={lockInputs}
                onChange={(event) => {
                  const value = event.target.value;
                  const nonblank = Boolean(value.trim());
                  setHasKey(nonblank);
                  setKeyDraft(value !== "");
                  setKeyIssue(
                    !nonblank
                      ? null
                      : value === refusedValue.current
                        ? refusedText
                        : keyProblem(value),
                  );
                }}
                onPaste={(event) => {
                  // Password inputs sanitize pasted line breaks before onChange.
                  // Reject those bytes instead of silently sending a modified key.
                  const pasted = event.clipboardData.getData("text");
                  if (/[\r\n]/.test(pasted)) {
                    event.preventDefault();
                    setKeyIssue(keyProblem(pasted));
                  }
                }}
                autoComplete="new-password"
                sx={KEY_FIELD_SX}
                error={Boolean(keyIssue)}
                helperText={keyMessage}
                FormHelperTextProps={keyIssue ? { role: "alert" } : undefined}
                inputProps={{
                  spellCheck: false,
                  autoCapitalize: "off",
                  "aria-describedby": [
                    keyMessage && `${keyFieldId}-helper-text`,
                    keyHelpId,
                    vaultId,
                  ]
                    .filter(Boolean)
                    .join(" "),
                }}
              />
            </>
          )}
          <KeyHelp id={keyHelpId} provider={provider} app={app} />
        </Box>
      ) : (
        <Typography typography="s2" color="text.secondary">
          {placementText(credential)}
        </Typography>
      )}

      {error && <Alert severity="error">{error}</Alert>}

      {step === "add" && (
        <>
          {takesKey && (waiting || turnsOn) && (
            <Box id={noticeId}>
              <Typography typography="s2" color="text.secondary">
                {waiting
                  ? WAITING_SWITCH
                  : "Connecting this app turns on connectors for this organization."}
              </Typography>
              {turnsOn && mcp.saved > 0 && (
                <Typography typography="s2" color="text.secondary">
                  {`Turning connectors on also activates ${mcp.saved} saved ${mcp.saved === 1 ? "server" : "servers"}.`}
                </Typography>
              )}
            </Box>
          )}
          <MCPTurnOnNotice
            id={noticeId}
            unreadSentence={takesKey ? UNREAD_SWITCH : MCP_MAY_TURN_ON}
            mcp={mcp}
          />
        </>
      )}

      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        spacing={1}
        useFlexGap
      >
        <Button
          type="submit"
          variant="contained"
          color="primary"
          size="small"
          data-testid="connect-primary-submit"
          sx={takesKey ? KEY_PRIMARY_SX : undefined}
          aria-describedby={
            step === "add" &&
            (mcp?.state === "unread" || (takesKey && (waiting || turnsOn)))
              ? noticeId
              : undefined
          }
          disabled={
            lockInputs ||
            waiting ||
            invalidKey ||
            isUnreadyManaged ||
            Object.keys(variableIssues).length > 0 ||
            Object.keys(partIssues).length > 0
          }
        >
          {isManaged
            ? pending
              ? "Enabling…"
              : turnsOn
                ? CONNECT_AND_TURN_ON
                : "Enable with managed key"
            : isUnreadyManaged
              ? "Managed key unavailable"
              : signIn
                ? pending
                  ? "Connecting…"
                  : turnsOn
                    ? CONNECT_AND_TURN_ON
                    : `Sign in with ${app.name}`
                : takesKey && pending
                  ? step === "add"
                    ? "Connecting…"
                    : "Saving key…"
                  : step === "key"
                    ? "Save key"
                    : turnsOn
                      ? CONNECT_AND_TURN_ON
                      : "Connect"}
        </Button>
        {(isManaged || isUnreadyManaged) && byoApiKeyProvider && (
          <Button
            type="button"
            variant="outlined"
            size="small"
            data-testid="switch-to-byo-api-key"
            disabled={lockInputs || Boolean(attempt)}
            onClick={() => onProvider(byoApiKeyProvider.id)}
          >
            Or use your own API key
          </Button>
        )}
        {!isManaged && isManagedDualMode && managedProvider && (
          <Button
            type="button"
            variant="outlined"
            size="small"
            data-testid="switch-to-managed-instant"
            disabled={lockInputs || Boolean(attempt)}
            onClick={() => onProvider(managedProvider.id)}
          >
            Use managed key
          </Button>
        )}
      </Stack>
    </Box>
  );
}

ConnectForm.propTypes = {
  gatewayId: PropTypes.string,
  app: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    default_provider: PropTypes.string,
  }).isRequired,
  // The picked provider's card; the drawer owns the pick.
  provider: PropTypes.object,
  providers: PropTypes.array.isRequired,
  // Picks another provider by id (the choice shows before a server exists).
  onProvider: PropTypes.func.isRequired,
  onDirtyChange: PropTypes.func,
  onDone: PropTypes.func,
  server: PropTypes.shape({
    server_id: PropTypes.string.isRequired,
    provider: PropTypes.string,
    catalog_ref: PropTypes.string,
  }),
  // Connect waits: the sign-in needs the org's own OAuth app first.
  held: PropTypes.bool,
  credentialScope: PropTypes.string,
  // The organization's MCP switch (mcp-turn-on.js mcpSwitch).
  mcp: PropTypes.shape({
    state: PropTypes.oneOf(["loading", "unread", "off", "on"]).isRequired,
    saved: PropTypes.number,
  }).isRequired,
};
