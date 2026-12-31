import React, {
  Suspense,
  lazy,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import { Icon } from "@iconify/react";
import ListItemText from "@mui/material/ListItemText";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Chip from "@mui/material/Chip";
import Tab from "@mui/material/Tab";
import Tooltip from "@mui/material/Tooltip";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import { CustomTabs } from "src/components/tabs/tabs";
import {
  useLocation,
  useNavigate,
  useNavigationType,
  useSearchParams,
} from "react-router-dom";

import { useAuthContext } from "src/auth/hooks";
import { useOrganization } from "src/contexts/OrganizationContext";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import {
  GatewayDetailDrawer,
  GatewayEmptyState,
  GatewayPageFrame,
} from "../components/frame";
import { useGatewayContext } from "../context/useGatewayContext";
import { requestBaseUrl } from "../utils/gatewayEndpoint";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useMCPStatus } from "../mcp/hooks/useMCPConfig";
import { useMCPOAuthServerMetadata } from "../mcp/hooks/useMCPOAuthServerMetadata";
import { usePendingApprovalCount } from "../mcp/hooks/usePendingApprovalCount";
import { InnerPillSwitch, mapLegacyMcpSlugToHub } from "./UnifiedMcpHubPanels";
import {
  MCP_CONNECT_OFF_NOTICE,
  releaseFeatures,
  releaseShown,
  releaseSwitchesOff,
} from "../mcp/hooks/useMCPReleaseFeatures";
import Typography from "@mui/material/Typography";
import { MCP_SETUP_GUIDE } from "../mcp/MCPOffState";
import { MCP_SAVED_SERVERS } from "../mcp/runtimeStrings";
import { getMCPServerId, getMCPServerToolCount } from "../mcp/utils";
import ServersTab from "../mcp/servers/ServersTab";
import {
  isMCPRuntimeKnownOn,
  isMCPRuntimeOff,
} from "../mcp/hooks/mcpRuntimeState";
import {
  HOSTED_UNAVAILABLE_MESSAGE,
  HOSTED_UNAVAILABLE_TITLE,
  HOSTED_UNKNOWN_MESSAGE,
  isGatewayRuntimeSurfaceOff,
  isHostedClosed,
  isHostedDeployment,
} from "../mcp/hooks/hostedAvailability";
import { useApiKeys } from "../keys/hooks/useApiKeys";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";
import { GatewayIcon } from "../shell/gateway-icons";
import {
  APP_STATUS,
  READINESS_STATUS,
  appCountText,
  appToolCount,
  authOptions as authOptionsOf,
  categoryLabel,
  connectableApps,
  currentProvider,
  effectiveTier,
  filterApps,
  groupCatalogVariants,
  hasTriggers,
  isInstantApp,
  isOneClickApp,
  confirmedAppCount,
  sortCatalogApps,
  suggestAppName,
  summarizeCatalogVariantCounts,
  totalCatalogTools,
} from "./catalog-model";
import { enqueueSnackbar } from "notistack";
import AppDetailDrawer from "./components/AppDetailDrawer";
import BrandedRedirectOverlay from "./components/BrandedRedirectOverlay";
import CatalogFilterRail from "./components/CatalogFilterRail";
import DiscardConnectorDraft from "./components/DiscardConnectorDraft";
import IntegrationsFilterBar from "./components/IntegrationsFilterBar";
import ConnectorsOffLine from "./components/ConnectorsOffLine";
import IntegrationsGrid from "./components/IntegrationsGrid";
import MyConnections from "./components/MyConnections";
import PopularConnectorsStrip, {
  InstantConnectorsStrip,
  MarketplaceMetricsStrip,
} from "./components/PopularConnectorsStrip";
import RemovalHoldNotice from "./components/RemovalHoldNotice";
import StartFromTaskStrip from "./components/StartFromTaskStrip";
import UniversalMcpHeroBanner from "./components/UniversalMcpHeroBanner";
import UniversalMcpModal from "./components/UniversalMcpModal";
import { matchesTaskIntent, rankForTaskIntent } from "./task-intents";
import { useQuickConnect } from "./hooks/useQuickConnect";
import { notify } from "./notify";

const ToolRouterDrawer = lazy(() => import("./components/ToolRouterDrawer"));
import {
  CONNECTION_SCOPES,
  isAppConnected,
  resolveConnectionScope,
} from "./connection-scope";
import {
  clearRemovalHold,
  NO_REMOVAL_STATUS,
  useRemovalHolds,
} from "./removal-hold";
import {
  useConnectorCatalog,
  useConnectorCatalogSearch,
  useRefreshConnectorState,
  useRefreshRemovalState,
} from "./hooks/useConnectorCatalog";
import { mcpSwitch as readMCPSwitch } from "./mcp-turn-on";
import { useConnectorNavigationGuard } from "./hooks/useConnectorNavigationGuard";
import {
  SIGN_IN_PARAM,
  catalogSignInReturn,
  ownGrantScope,
  scopedOAuthAccount,
  SIGN_IN_STORAGE_UNCHECKED,
} from "./signin-result";
import { useMyConnections } from "./hooks/useMyConnections";
import { oauthSwitchReadKey } from "./hooks/useMCPSwitch";
import {
  CUSTOM_SERVER_HREF,
  MCP_SERVERS_HREF,
  readConnectorFilters,
  requestAppHref,
  writeConnectorFilters,
} from "./links";
import { ownAppRoutes } from "./hooks/useOwnOAuthApp";
import { useAppliedCatalogReadiness } from "./hooks/useAppliedCatalogReadiness";
import { useUnconfirmedKeyReceipt } from "./key-attempts";
import {
  accountReadiness,
  catalogReadiness,
  catalogSignInReleased,
  readinessCutoverEnabled,
} from "./readiness-cutover";
import { PageLink } from "../components/frame";

const WorkspaceIntegrationsList = lazy(
  () => import("../../settings/integrations/IntegrationsList"),
);
const UnifiedMcpHubPanels = lazy(() => import("./UnifiedMcpHubPanels"));

const HUB_TABS = [
  { id: "connectors", icon: "integrations" },
  { id: "mcp", label: "MCP servers & bundles", icon: "mcp" },
  { id: "try", label: "Try a tool", icon: "cache" },
  { id: "security", label: "Security & approvals", icon: "guardrails" },
  { id: "calls", label: "Analytics & tool calls", icon: "logs" },
];

function HubTabLabel({ icon, labelText, badgeCount }) {
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "center", gap: 0.75 }}
    >
      <GatewayIcon name={icon} size={15} />
      <span>{labelText}</span>
      {badgeCount > 0 && (
        <Chip
          component="span"
          size="small"
          variant="outlined"
          color="warning"
          label={badgeCount}
          data-testid="hub-approvals-badge"
        />
      )}
    </Box>
  );
}

HubTabLabel.propTypes = {
  icon: PropTypes.string.isRequired,
  labelText: PropTypes.string.isRequired,
  badgeCount: PropTypes.number,
};

const formatHubSubtitle = (catalogCounts, { complete = true } = {}) => {
  if (!catalogCounts || catalogCounts.total <= 0) {
    return "Connect SaaS apps and custom MCP servers to your gateway.";
  }
  if (!complete) {
    return "Loading full connector catalog — showing apps loaded so far.";
  }
  const unique = catalogCounts.uniqueApps || catalogCounts.total;
  const appNoun = unique === 1 ? "unique app" : "unique apps";
  const methods = catalogCounts.connectionMethods || 0;
  const methodNoun = methods === 1 ? "connection method" : "connection methods";
  const methodSegment =
    methods > 0 ? ` across ${methods.toLocaleString()} ${methodNoun}` : "";
  return `Connect ${unique.toLocaleString()} ${appNoun}${methodSegment} and custom MCP servers.`;
};

const INITIAL_FACETS = {
  search: "",
  category: null,
  auth: null,
  availability: null,
};
const BACK_TO_CONNECTORS = "Back to Connectors";
const ORIGIN = "connectorCatalogOrigin";
const filterKey = (filters) =>
  writeConnectorFilters(new URLSearchParams(), filters).toString();

function setOffset(element, top = 0, left) {
  if (!element) return;
  element.scrollTop = Math.max(
    0,
    Math.min(top, element.scrollHeight - element.clientHeight),
  );
  if (left != null) element.scrollLeft = left;
}

function catalogPagePosition(root, position) {
  const main = root?.closest("main");
  const documentOwner = document.scrollingElement;
  const owner =
    main && main.scrollHeight > main.clientHeight ? main : documentOwner;
  const edge =
    owner === main && main
      ? Math.max(0, main.getBoundingClientRect().top + main.clientTop)
      : 0;
  const narrowRows = Array.from(
    root?.querySelectorAll("[data-catalog-row]") ?? [],
  );
  if (position === undefined) {
    const anchor = narrowRows.find(
      (row) => row.getBoundingClientRect().bottom > edge,
    );
    return {
      main: main?.scrollTop ?? 0,
      page: documentOwner?.scrollTop ?? 0,
      mainLeft: main?.scrollLeft ?? 0,
      pageLeft: documentOwner?.scrollLeft ?? 0,
      anchor: anchor
        ? {
            id: anchor.dataset.catalogRow,
            top: anchor.getBoundingClientRect().top - edge,
          }
        : null,
    };
  }
  const row =
    position?.anchor &&
    narrowRows.find((item) => item.dataset.catalogRow === position.anchor.id);
  const anchored =
    row && owner
      ? owner.scrollTop +
        row.getBoundingClientRect().top -
        edge -
        position.anchor.top
      : null;
  setOffset(
    documentOwner,
    owner === documentOwner && anchored != null ? anchored : position?.page,
    position?.pageLeft,
  );
  setOffset(
    main,
    owner === main && anchored != null ? anchored : position?.main,
    position?.mainLeft,
  );
  return null;
}

const APP_PARAM = "app";
const VIEW_PARAM = "view";
const LAYOUT_STORAGE_KEY = "gateway-integrations-layout-v1";
// Where a gateway connect link lands: ?connect=<server_id>&binding=<sealed>
// (the API's console_connect_url).
const CONNECT_PARAM = "connect";
const BINDING_PARAM = "binding";
// What the page is for, in one sentence, under the header of its off state.
const PAGE_SUMMARY = "Connect the apps your agents call through the gateway.";

const MEMBER_SUMMARY = "Browse apps for your organization's gateway.";
const DEPLOYMENT_UNAVAILABLE = "Connectors aren't available in this deployment";
// What Connectors do, said once on the unavailable state.
const CONNECTORS_PURPOSE =
  "Connectors link the SaaS apps and MCP servers your agents call through the gateway, with credentials and access managed in one place.";
// Why they are off, from what the status read tells us.
const MCP_OFF_REASON =
  "This deployment's gateway runs without MCP, which Connectors need.";
const SERVICE_OFF_REASON =
  "The Connectors service isn't enabled for this deployment.";

// The page's unavailable state: the Design System empty state, near the
// top under the page header, with the setup guide as the one primary action
// and Go back as the secondary.
function ConnectorsUnavailableState({
  title,
  purpose,
  reason,
  guideHref,
  onRetry,
}) {
  const guide = guideHref ? (
    <Button
      component="a"
      href={guideHref}
      target="_blank"
      rel="noopener noreferrer"
      variant="contained"
      color="primary"
      size="small"
      endIcon={<Icon icon="solar:arrow-right-up-linear" width={14} />}
    >
      Open setup guide
    </Button>
  ) : null;
  const retry = onRetry ? (
    <Button variant="outlined" size="small" onClick={onRetry}>
      Try again
    </Button>
  ) : null;
  return (
    <EmptyState
      icon={<GatewayIcon name="integrations" size={20} />}
      title={title}
      description={
        <Box
          component="span"
          data-testid="connectors-off-state"
          sx={{ display: "flex", flexDirection: "column", gap: 1 }}
        >
          {purpose && <span>{purpose}</span>}
          {reason && <span>{reason}</span>}
        </Box>
      }
      action={guide || retry}
      secondaryAction={
        <Button
          component={RouterLink}
          href={paths.dashboard.gateway.root}
          variant="outlined"
          size="small"
        >
          Go back
        </Button>
      }
      sx={{ flexGrow: 0, pt: 6, pb: 6 }}
    />
  );
}

ConnectorsUnavailableState.propTypes = {
  title: PropTypes.string.isRequired,
  purpose: PropTypes.string,
  reason: PropTypes.string,
  guideHref: PropTypes.string,
  onRetry: PropTypes.func,
};
const ACTION_SX = {
  maxWidth: "100%",
  overflowWrap: "anywhere",
  "&:focus-visible, &.Mui-focusVisible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};
const INLINE_ACTION_SX = {
  ...ACTION_SX,
  display: "inline-flex",
  alignItems: "center",
};
const EMPTY_SX = {
  "& .MuiButton-root": ACTION_SX,
  "& p": { color: "text.secondary" },
};
const MAIL_INTENT = new Map(
  ["gmail", "agentmail", "microsoft-outlook"].map((id, index) => [id, index]),
);
const categoryIds = (app) =>
  [app.ee_category, ...(app.categories || [])].filter(Boolean);
const formatCategory = (id) => (id === "crm" ? "CRM" : categoryLabel(id));

function catalogResults(apps, filters, readiness) {
  if (filters.search.trim().toLowerCase() !== "mail")
    return filterApps(apps, filters, readiness);
  // Only this query has an explicit intent order. Keep all facets in force,
  // including for compound names (Gmail and AgentMail).
  const scope = filterApps(apps, { ...filters, search: "" }, readiness);
  const boosted = scope
    .filter(({ id }) => MAIL_INTENT.has(id))
    .sort(
      (left, right) => MAIL_INTENT.get(left.id) - MAIL_INTENT.get(right.id),
    );
  return [
    ...boosted,
    ...filterApps(scope, filters, readiness).filter(
      ({ id }) => !MAIL_INTENT.has(id),
    ),
  ];
}

function oneEdit(left, right) {
  const [short, long] =
    left.length <= right.length ? [left, right] : [right, left];
  if (short === long || long.length - short.length > 1) return false;
  let i = 0;
  while (short[i] === long[i] && i < short.length) i += 1;
  if (short.length !== long.length) return short.slice(i) === long.slice(i + 1);
  return (
    short.slice(i + 1) === long.slice(i + 1) ||
    (short[i] === long[i + 1] &&
      short[i + 1] === long[i] &&
      short.slice(i + 2) === long.slice(i + 2))
  );
}

function catalogCorrection(apps, filters, readiness) {
  const name = suggestAppName(apps, filters, readiness);
  if (
    name &&
    catalogResults(apps, { ...filters, search: name }, readiness).length
  )
    return name;
  const rawQuery = filters.search.trim().toLowerCase();
  const compactQuery = (rawQuery.match(/[\p{L}\p{M}\p{N}]+/gu) || []).join("");
  const query = /^[\p{L}\p{M}\p{N}]{4,}$/u.test(rawQuery)
    ? rawQuery
    : compactQuery.length >= 4 && /\s|-|_/.test(rawQuery)
      ? compactQuery
      : "";
  if (!query) return null;
  const scope = filterApps(apps, { ...filters, search: "" }, readiness);
  const words = new Set();
  for (const app of scope) {
    const text = [
      app.name,
      ...(app.tags || []),
      ...categoryIds(app).map(formatCategory),
    ].join(" ");
    for (const word of text.toLowerCase().match(/[\p{L}\p{M}\p{N}]+/gu) || [])
      words.add(word);
    if (categoryIds(app).includes("scheduling")) words.add("calendar");
    if (categoryIds(app).includes("email")) words.add("mail");
  }
  const matches = [...words].filter(
    (word) =>
      oneEdit(query, word) &&
      catalogResults(scope, { ...filters, search: word }, readiness).length,
  );
  return matches.length === 1 ? matches[0] : null;
}

// Save responses update the config cache before its scoped read finishes.
// The catalog does not announce that saved connectors are on from that
// intermediate cache. Keep a previously verified off fact for this scope
// while waiting, and clear it on a typed read failure.
function useCatalogSwitch(gatewayId, orgId, enabled) {
  const query = useGatewayConfig(gatewayId, {
    enabled: Boolean(gatewayId) && enabled,
    meta: { errorHandled: true },
  });
  // A save made while the switch was off holds that fact until its own
  // config read settles (withOAuthSwitchRead).
  const { data: heldRead } = useQuery({
    queryKey: oauthSwitchReadKey(orgId),
    enabled: false,
  });
  const lastOff = useRef(null);
  const read = readMCPSwitch(query);
  const refreshing = query.isPending || query.isFetching || query.isStale;
  useEffect(() => {
    if (!enabled || query.isError) lastOff.current = null;
    else if (!refreshing) {
      lastOff.current =
        read.state === "off" ? { gatewayId, orgId, saved: read.saved } : null;
    }
  }, [
    enabled,
    gatewayId,
    orgId,
    query.isError,
    read.state,
    read.saved,
    refreshing,
  ]);
  if (query.isError) return read;
  if (heldRead?.previous?.state === "off")
    return { state: "off", saved: heldRead.previous.saved };
  if (!refreshing) return { ...read, version: query.data?.version };
  const off = lastOff.current;
  return off?.gatewayId === gatewayId && off?.orgId === orgId
    ? { state: "off", saved: off.saved }
    : { state: "loading", saved: 0 };
}

// Providers, Tools & Keys > Connectors, on
// the gateway page frame: every app the org can add from the connector
// catalog on this build (one shared API key or token, or no key), plus Custom
// MCP on the MCP page's Servers tab. One view: the filter bar, one grid of
// apps, one empty state, and the gateway detail drawer to connect an app
// with its key and read its access control. Connecting and disconnecting
// change the org's gateway config: Owner or Admin only (useGatewayAdmin,
// the catalog API's IsOrgGatewayAdmin); every read stays open.
//
// Every app connects through the gateway's MCP. On a deployment that runs
// with MCP off the gateway has no MCP route, so an add could only fail: the
// page then shows the MCP page's off state, with no app, Connect or Custom
// MCP action. A status that cannot be read is no such state (an outage), and
// until the status is known the page shows neither apps nor "no apps".
//
// Above the apps, "Your accounts" (MyConnections) lists the reader's own
// account on each of the organization's per-person MCP servers, for every
// member whatever their role. It shows when there is one, or when a gateway
// connect link landed here; a link only marks its server's row, and a
// sign-in starts only when the reader chooses Connect.
export default function IntegrationsSection() {
  const navigate = useNavigate();
  const location = useLocation();
  const action = useNavigationType();
  const [draftVersion, setDraftVersion] = useState(0);
  const [routerOpen, setRouterOpen] = useState(false);
  const [universalMcpOpen, setUniversalMcpOpen] = useState(false);
  const [moreAnchorEl, setMoreAnchorEl] = useState(null);
  const [scopeFilter, setScopeFilter] = useState("all");
  const [activeIntent, setActiveIntent] = useState(null);
  const [oneClickOnly, setOneClickOnly] = useState(false);
  const [instantOnly, setInstantOnly] = useState(false);
  const [triggersOnly, setTriggersOnly] = useState(false);
  const [sortMode, setSortMode] = useState(null);
  const [layout, setLayout] = useState(() => {
    try {
      const saved = window.localStorage?.getItem(LAYOUT_STORAGE_KEY);
      if (saved === "grid" || saved === "list") return saved;
    } catch {
      // Ignore storage failures in restricted contexts.
    }
    return "grid";
  });
  const changeLayout = useCallback((next) => {
    setLayout(next);
    try {
      window.localStorage?.setItem(LAYOUT_STORAGE_KEY, next);
    } catch {
      // Ignore storage failures in restricted contexts.
    }
  }, []);
  const resetDraft = useCallback(
    () => setDraftVersion((version) => version + 1),
    [],
  );
  const {
    reportKey,
    reportOAuth,
    requestNavigation,
    reviewKind,
    keepEditing,
    discard,
  } = useConnectorNavigationGuard(resetDraft);
  const { canEdit } = useGatewayAdmin();
  const { currentOrganizationId: orgId } = useOrganization();
  const { user } = useAuthContext();
  const viewerId = user?.id;
  const [ownRemoval, setOwnRemoval] = useState(null);
  const ownRemovalScope = `${orgId}:${viewerId}`;
  const ownRemovalResults =
    ownRemoval?.scope === ownRemovalScope ? ownRemoval.results : undefined;
  const currentOwnRemovalScope = useRef(ownRemovalScope);
  currentOwnRemovalScope.current = ownRemovalScope;
  const recordOwnRemoval = (id, outcome) => {
    if (currentOwnRemovalScope.current !== ownRemovalScope) return;
    setOwnRemoval((old) => ({
      scope: ownRemovalScope,
      results: {
        ...(old?.scope === ownRemovalScope ? old.results : {}),
        [id]: outcome,
      },
    }));
  };
  // GatewayGuard renders this page only once the gateway id is known.
  const {
    gatewayId,
    gateway: gatewayInfo,
    hosted,
    deploymentModeConfirmed,
  } = useGatewayContext();
  // The address the drawers' copy-ready snippets and Connect via MCP use: the
  // gateway's public URL when a reader could call it, else the one worked out
  // from this page, else the labelled placeholder.
  const snippetBase = requestBaseUrl(gatewayInfo?.baseUrl, {
    hosted,
    deploymentModeConfirmed,
  });
  const statusRead = useMCPStatus(gatewayId);
  const {
    data: mcpStatus,
    isPending: statusPending,
    isError: statusError,
  } = statusRead;
  // Client OAuth for MCP clients (the same flag the MCP > Clients tab reads).
  // Unknown or unreadable status counts as off, so the dialog never offers an
  // OAuth sign-in the gateway will refuse.
  const universalMcpClientOAuth =
    !statusError && mcpStatus?.features?.client_oauth === true;
  const universalMcpOAuthMetadataQuery = useMCPOAuthServerMetadata({
    enabled: universalMcpOpen && universalMcpClientOAuth,
  });
  const universalMcpConfigQuery = useGatewayConfig(gatewayId, {
    enabled: Boolean(gatewayId) && (universalMcpOpen || routerOpen),
    meta: { errorHandled: true },
  });
  const universalMcpKeysQuery = useApiKeys(gatewayId, {
    enabled: Boolean(gatewayId) && universalMcpOpen,
    meta: { errorHandled: true },
  });
  const pendingApprovals = usePendingApprovalCount(
    gatewayId,
    Boolean(gatewayId) &&
      !statusError &&
      mcpStatus?.features?.approvals === true,
  );
  const hostedDeployment = isHostedDeployment({
    status: mcpStatus,
    gatewayHosted: hosted,
    deploymentModeConfirmed,
  });
  const hostedSurfaceClosed = isHostedClosed({
    status: mcpStatus,
    isError: statusError,
    isLoading: statusPending,
    gatewayHosted: hosted,
    deploymentModeConfirmed,
  });
  const mcpOff =
    isMCPRuntimeOff(mcpStatus) || isGatewayRuntimeSurfaceOff(mcpStatus);
  const runtimeBlocked =
    mcpStatus?.reason === "gateway_unreachable" ||
    statusRead.error?.code === "gateway_unreachable";
  const { catalog: catalogReadable, catalogConnect } =
    releaseFeatures(statusRead);
  // The catalog reads, but its separate write gate is shut.
  const catalogWriteLimited = catalogReadable && !catalogConnect;
  const cutover = readinessCutoverEnabled();
  const oauthSignInReleased = !mcpOff && catalogSignInReleased(statusRead);
  const oauthCatalogVisible = catalogSignInReleased({ data: mcpStatus });
  // The grid, filter bar and drawer stay while the status loads or fails
  // (each with its own loading or error state); only a catalog switch that
  // is off, or MCP off at runtime, replaces them.
  const { catalog } = releaseShown(statusRead);
  const catalogOff = releaseSwitchesOff(statusRead).catalog;
  // The last catalog response was itself authorized for this scoped read.
  // Keep the read projection stable on a status error; writes use the
  // separate affirmative releaseFeatures result above.
  const upstreamOAuth = mcpStatus?.features?.upstream_oauth === true;
  const k2Apps = mcpStatus?.features?.k2_apps === true;
  const catalogRead = useConnectorCatalog({
    enabled: !mcpOff && catalog,
    gatewayId,
    orgId,
    viewerId,
    upstreamOAuth,
    k2Apps,
  });
  const {
    data,
    isLoading: catalogLoading,
    isLoadingMore: catalogLoadingMore,
    isComplete: catalogComplete,
    isFetching: catalogFetching,
    isPaused: catalogPaused,
    isStale: catalogStale,
    isError,
    refetch,
  } = catalogRead;
  // The organization's saved MCP setting: while it is off, no card offers a
  // Connect and the page says so once.
  const mcpSwitch = useCatalogSwitch(gatewayId, orgId, !mcpOff && catalog);
  const appliedEvidence = useAppliedCatalogReadiness(
    orgId,
    gatewayId,
    mcpSwitch.version,
  );
  const unconfirmedKeyReceipt = useUnconfirmedKeyReceipt(orgId, gatewayId);
  const connectorsOff = mcpSwitch.state === "off";
  const filterBarRef = useRef(null);
  const catalogBody = useRef(null);
  const gridNavigation = useRef(null);
  const detailPaper = useRef(null);
  const pendingCategory = useRef(null);
  const previousDrawer = useRef(null);
  const [returnRequest, setReturnRequest] = useState(null);
  const [searchParams] = useSearchParams();
  const resolveHubFromSearch = useCallback((params) => {
    const explicitHub = params.get("hub");
    const explicitSub = params.get("sub") || "";
    if (explicitHub && HUB_TABS.some((t) => t.id === explicitHub)) {
      if (
        explicitHub === "calls" &&
        !explicitSub &&
        (params.has("call") || params.has("server") || params.has("run"))
      ) {
        return { hub: explicitHub, sub: "log" };
      }
      return { hub: explicitHub, sub: explicitSub };
    }
    const legacyTab = params.get("tab");
    if (legacyTab) {
      const mapped = mapLegacyMcpSlugToHub(legacyTab);
      if (mapped) {
        if (
          mapped.hub === "calls" &&
          !mapped.sub &&
          (params.get("sub") === "log" ||
            params.has("call") ||
            params.has("server") ||
            params.has("run"))
        ) {
          return { hub: mapped.hub, sub: "log" };
        }
        return mapped;
      }
    }
    if (params.has("slack") || params.has("github")) {
      return { hub: "connectors", sub: "workspace" };
    }
    return { hub: "connectors", sub: "marketplace" };
  }, []);
  const [{ hub: activeHub, sub: activeSub }, setHubState] = useState(() =>
    resolveHubFromSearch(searchParams),
  );
  useEffect(() => {
    const fromParams = resolveHubFromSearch(searchParams);
    if (
      searchParams.has("hub") ||
      searchParams.has("tab") ||
      searchParams.has("slack") ||
      searchParams.has("github")
    ) {
      setHubState(fromParams);
    }
  }, [searchParams, resolveHubFromSearch]);

  const selectHub = useCallback(
    (nextHub, nextSub = "") => {
      const resolvedSub =
        nextSub ||
        (nextHub === "connectors"
          ? "marketplace"
          : nextHub === "mcp"
            ? "overview"
            : nextHub === "security"
              ? "guardrails"
              : "");
      setHubState({ hub: nextHub, sub: resolvedSub });
      const params = new URLSearchParams(searchParams);
      params.delete("tab");
      if (nextHub === "connectors" && resolvedSub === "marketplace") {
        params.delete("hub");
        params.delete("sub");
      } else {
        params.set("hub", nextHub);
        if (resolvedSub) params.set("sub", resolvedSub);
        else params.delete("sub");
      }
      navigate(
        {
          pathname: location.pathname,
          search: params.toString(),
          hash: location.hash,
        },
        { replace: true, state: location.state },
      );
    },
    [navigate, searchParams, location.pathname, location.hash, location.state],
  );

  const openConnectorUsage = useCallback(
    (app) => {
      const connectorId = app?.id ? String(app.id) : "";
      setHubState({ hub: "calls", sub: "analytics" });
      const params = new URLSearchParams(searchParams);
      params.delete("tab");
      params.delete(APP_PARAM);
      params.set("hub", "calls");
      params.set("sub", "analytics");
      if (connectorId) params.set("connector_id", connectorId);
      else params.delete("connector_id");
      params.delete("user_id");
      params.delete("api_key_id");
      navigate(
        {
          pathname: location.pathname,
          search: params.toString(),
          hash: location.hash,
        },
        { replace: false, state: location.state },
      );
    },
    [navigate, searchParams, location.pathname, location.hash, location.state],
  );

  const openConnectorCallLogs = useCallback(
    ({ connectorId, userId, apiKeyId, callId, range, scope } = {}) => {
      setHubState({ hub: "calls", sub: "log" });
      const params = new URLSearchParams(searchParams);
      params.delete("tab");
      params.delete(APP_PARAM);
      params.set("hub", "calls");
      params.set("sub", "log");
      if (connectorId) params.set("connector_id", String(connectorId));
      else params.delete("connector_id");
      if (userId) params.set("user_id", String(userId));
      else params.delete("user_id");
      if (apiKeyId) params.set("api_key_id", String(apiKeyId));
      else params.delete("api_key_id");
      if (callId) params.set("call", String(callId));
      else params.delete("call");
      if (range) params.set("range", String(range));
      else params.delete("range");
      if (scope && scope !== "all") params.set("scope", String(scope));
      else params.delete("scope");
      navigate(
        {
          pathname: location.pathname,
          search: params.toString(),
          hash: location.hash,
        },
        { replace: false, state: location.state },
      );
    },
    [navigate, searchParams, location.pathname, location.hash, location.state],
  );
  const { pathname, hash, state, search, key: entryKey } = location;
  const canonical =
    pathname.replace(/\/$/, "") === paths.dashboard.gateway.integrations;
  const hasApp = searchParams.has(APP_PARAM);
  const linkedId = searchParams.get(APP_PARAM);
  const origin = state?.[ORIGIN]?.pathname === pathname ? state[ORIGIN] : null;
  const browserEntry = () => {
    const entry = window.history.state;
    return Number.isInteger(entry?.idx) && (entry.key || "default") === entryKey
      ? entry
      : null;
  };
  const replaceSearch = useCallback(
    (params, nextState = state) => {
      navigate(
        { pathname, search: params.toString(), hash },
        { replace: true, state: nextState },
      );
    },
    [navigate, pathname, hash, state],
  );
  // Reopening an indexed drawer must not authorize an app or revive actions
  // solely from history. Even a warm query gets a new read for this address.
  const verificationKey =
    canonical && hasApp && origin && action === "POP"
      ? JSON.stringify([
          entryKey,
          gatewayId,
          orgId,
          viewerId,
          upstreamOAuth,
          k2Apps,
        ])
      : null;
  const [addressRead, setAddressRead] = useState(null);
  const [retryAddress, setRetryAddress] = useState(0);
  const verifyAddress = Boolean(verificationKey && catalog && !mcpOff);
  useEffect(() => {
    if (!verifyAddress) {
      setAddressRead(null);
      return undefined;
    }
    let live = true;
    refetch({ cancelRefetch: false }).then((result) => {
      if (live)
        setAddressRead({ key: verificationKey, success: result.isSuccess });
    });
    return () => {
      live = false;
    };
  }, [refetch, retryAddress, verificationKey, verifyAddress]);
  const checkingAddress = verifyAddress && addressRead?.key !== verificationKey;
  const addressFailed =
    verifyAddress &&
    addressRead?.key === verificationKey &&
    !addressRead.success;
  // A connect link's binding is kept for this visit only and dropped from
  // the address at once, so it is neither bookmarked nor shared onward.
  const [landing, setLanding] = useState(() => ({
    serverId: searchParams.get(CONNECT_PARAM) || null,
    binding: searchParams.get(BINDING_PARAM) || null,
  }));
  const spendBinding = useCallback(
    () => setLanding((current) => ({ ...current, binding: null })),
    [],
  );
  const myConnections = useMyConnections({
    enabled: !mcpOff && upstreamOAuth,
    k2Apps,
    orgId,
    viewerId,
  });
  const [toolsRefusal, setToolsRefusal] = useState(null);
  const ownRows = useMemo(
    () =>
      myConnections.data?.map((row) => {
        const current = scopedOAuthAccount(row);
        if (
          row.status === "active" &&
          toolsRefusal === ownGrantScope(row, orgId, viewerId)
        ) {
          return { ...current, status: "needs_reauth", connected: false };
        }
        return current;
      }),
    [myConnections.data, orgId, toolsRefusal, viewerId],
  );
  // A capability change must not resurrect a cached account on a Google,
  // Microsoft or Arcade sign-in app, or the empty state of a deep link to an
  // account this deployment now omits.
  const visibleLanding =
    k2Apps ||
    (Array.isArray(ownRows) &&
      ownRows.some((row) => row.server_id === landing.serverId))
      ? landing
      : { serverId: null, binding: null };
  const ownAppStorable = upstreamOAuth && Boolean(ownAppRoutes());
  const managedInstantEnabled =
    mcpStatus?.features?.managed_connectors === true ||
    (hosted === true &&
      !hostedSurfaceClosed &&
      mcpStatus?.gateway_tools_enabled === true);
  const rawSearchParam = readConnectorFilters(searchParams).search;
  const serverSearchRead = useConnectorCatalogSearch({
    enabled: Boolean(
      !mcpOff &&
        catalog &&
        rawSearchParam.trim() &&
        !catalogComplete &&
        (catalogLoadingMore || Boolean(data?.apps?.length)),
    ),
    search: rawSearchParam,
    gatewayId,
    orgId,
    viewerId,
    upstreamOAuth,
    k2Apps,
  });
  const mergedRawApps = useMemo(() => {
    const base = data?.apps || [];
    const extra = serverSearchRead.data?.apps;
    if (!Array.isArray(extra) || extra.length === 0) return base;
    const seen = new Set(base.map((app) => app?.id));
    const combined = [...base];
    for (const app of extra) {
      if (app?.id && !seen.has(app.id)) {
        seen.add(app.id);
        combined.push(app);
      }
    }
    return combined;
  }, [data?.apps, serverSearchRead.data?.apps]);
  const apps = useMemo(
    () =>
      catalog
        ? groupCatalogVariants(
            connectableApps(mergedRawApps, {
              ownAppStorable,
              upstreamOAuth,
              k2Apps,
              oauthSetupOnly: !oauthCatalogVisible,
              managedInstantEnabled,
            }),
          )
        : [],
    [
      mergedRawApps,
      catalog,
      ownAppStorable,
      upstreamOAuth,
      k2Apps,
      oauthCatalogVisible,
      managedInstantEnabled,
    ],
  );
  const authOptions = useMemo(() => authOptionsOf(apps), [apps]);
  const categories = useMemo(
    () =>
      [...new Set(apps.flatMap(categoryIds))]
        .map((id) => ({ id, label: formatCategory(id) }))
        .sort((a, b) => a.label.localeCompare(b.label)),
    [apps],
  );
  const inputs = readConnectorFilters(searchParams);
  const filters = {
    ...inputs,
    view:
      inputs.view === "needs-sign-in" &&
      !(catalogConnect && oauthSignInReleased)
        ? "all"
        : inputs.view,
    category: categories.some(({ id }) => id === inputs.category)
      ? inputs.category
      : null,
    auth: authOptions.some(({ id }) => id === inputs.auth) ? inputs.auth : null,
    availability:
      inputs.availability === "available" && !catalogConnect
        ? null
        : inputs.availability,
  };
  const setFilters = (update) => {
    const next = typeof update === "function" ? update(filters) : update;
    setReturnRequest(null);
    replaceSearch(
      writeConnectorFilters(new URLSearchParams(searchParams), next),
    );
  };
  // Changing views must not normalize away bookmarked search or facets.
  const selectView = (view) => {
    const next = new URLSearchParams(searchParams);
    if (view === "all") next.delete(VIEW_PARAM);
    else next.set(VIEW_PARAM, view);
    setReturnRequest(null);
    replaceSearch(next);
  };
  const changeFilters = (next) => {
    if (next.view !== filters.view) selectView(next.view);
    else setFilters(next);
  };
  const usableCatalog = apps.length > 0;
  const failed = !usableCatalog && (statusError || isError);
  const isLoading =
    !usableCatalog &&
    !failed &&
    (catalogLoading ||
      catalogFetching ||
      catalogPaused ||
      statusPending ||
      statusRead.isLoading);
  const description = canEdit ? PAGE_SUMMARY : MEMBER_SUMMARY;
  const catalogCurrent =
    Boolean(data) &&
    !catalogLoading &&
    !catalogFetching &&
    !catalogStale &&
    !checkingAddress &&
    !addressFailed &&
    !isError;
  const ownAccountsCurrent =
    upstreamOAuth &&
    myConnections.isSuccess &&
    !myConnections.isFetching &&
    !myConnections.isStale;
  const readinessByApp = useMemo(
    () =>
      new Map(
        apps.map((app) => [
          app.id,
          catalogReadiness(app, {
            cutover,
            orgId,
            viewerId,
            gatewayId,
            catalogCurrent,
            ownAccountsCurrent,
            ownAccounts: ownRows,
            oauthLive: catalogConnect && oauthSignInReleased,
            switchState: mcpSwitch.state,
            blocked: runtimeBlocked,
            canManage: canEdit,
            evidenceFor: (server) => {
              const shared =
                server.credential_mode === "shared" &&
                Array.isArray(server.accounts) &&
                server.accounts.find(
                  (account) =>
                    account.scope === "shared" && account.status === "active",
                );
              return {
                ...appliedEvidence(app, server),
                keySyncUnconfirmed: unconfirmedKeyReceipt(app, server),
                ...(shared && {
                  account: { ...shared, server_id: server.server_id },
                  accountCurrent: catalogCurrent,
                }),
              };
            },
          }),
        ]),
      ),
    [
      apps,
      catalogConnect,
      cutover,
      oauthSignInReleased,
      orgId,
      viewerId,
      gatewayId,
      catalogCurrent,
      ownAccountsCurrent,
      ownRows,
      mcpSwitch.state,
      runtimeBlocked,
      canEdit,
      appliedEvidence,
      unconfirmedKeyReceipt,
    ],
  );
  const readinessByServer = new Map(
    [...readinessByApp.values()].flatMap((state) =>
      state.methods.map((method) => [method.server.server_id, method]),
    ),
  );
  const accountStatuses = new Map(
    (ownRows || []).map((row) => [
      row.server_id,
      accountReadiness(row, {
        current: ownAccountsCurrent,
        switchState: mcpSwitch.state,
        matched: readinessByServer.get(row.server_id),
      }),
    ]),
  );
  const { holds, invalid, dismissInvalid } = useRemovalHolds();
  const refreshRemoval = useRefreshRemovalState();
  const [checkingRemoval, setCheckingRemoval] = useState(false);
  const [hiddenFresh, setHiddenFresh] = useState(null);
  const finishHiddenFresh = useCallback((verified) => {
    setHiddenFresh((current) => (current === verified ? null : current));
  }, []);
  const [dismissedHiddenRemoval, setDismissedHiddenRemoval] = useState(null);
  const heldAppIds = useMemo(
    () => new Set(holds.map((hold) => hold.appSlug)),
    [holds],
  );
  const heldServers = useMemo(() => {
    const byServer = new Map();
    for (const hold of holds) {
      const currentServers =
        data?.apps?.find((entry) => entry.id === hold.appSlug)?.servers || [];
      for (const id of [
        ...hold.serverIds,
        ...currentServers.map((server) => server.server_id),
      ]) {
        byServer.set(id, hold);
      }
    }
    return byServer;
  }, [data, holds]);
  const isAppHeld = useCallback(
    (app) =>
      heldAppIds.has(app.id) ||
      Boolean(app.variantIds?.some((id) => heldAppIds.has(id))),
    [heldAppIds],
  );
  const confirmed = useCallback(
    (app) => !isAppHeld(app) && readinessByApp.get(app.id)?.confirmed === true,
    [isAppHeld, readinessByApp],
  );
  const hasUncheckedSaved = apps.some(
    (app) =>
      !heldAppIds.has(app.id) &&
      readinessByApp
        .get(app.id)
        .methods.some(
          (method) =>
            !method.confirmed &&
            (method.stored ||
              method.status === READINESS_STATUS.SETUP_SAVED ||
              method.status === READINESS_STATUS.SETUP_ONLY),
        ),
  );
  // The method contract owns eligibility and URL validation. An initial
  // sign-in cue additionally requires the viewer's explicit unsigned row,
  // not a revoked grant (which may instead offer a recovery action).
  const unsignedApps = new Set();
  if (catalogConnect && oauthSignInReleased && ownAccountsCurrent) {
    const unsignedServers = new Set(
      ownRows
        .filter(
          (row) =>
            row.status === null && (!row.start || row.start.state === "ready"),
        )
        .map((row) => row.server_id),
    );
    for (const [appId, state] of readinessByApp) {
      if (
        !heldAppIds.has(appId) &&
        !state.confirmed &&
        state.methods.some(
          (method) =>
            method.method === "personal_oauth" &&
            method.canStart &&
            unsignedServers.has(method.server.server_id),
        )
      )
        unsignedApps.add(appId);
    }
  }
  const needsSignIn = (app) => unsignedApps.has(app.id);
  const readiness = { confirmed, needsSignIn };
  const scoped = apps.filter((app) => {
    if (filters.availability === "held")
      return app.status === APP_STATUS.COMING_SOON;
    if (filters.availability !== "available") return true;
    return (
      catalogConnect &&
      !heldAppIds.has(app.id) &&
      app.status !== APP_STATUS.COMING_SOON &&
      app.providers.length > 0 &&
      !app.servers.length &&
      !app.providers.some((provider) => provider.connect?.configured === true)
    );
  });
  const baseVisible = catalogResults(scoped, filters, readiness);
  const connectedSummary = useMemo(() => {
    let personalCount = 0;
    let workspaceCount = 0;
    let personalTools = 0;
    let workspaceTools = 0;
    let hasUnknownTools = false;
    const connectedApps = [];
    for (const app of apps) {
      if (!isAppConnected(app, readinessByApp)) continue;
      const appScope = resolveConnectionScope(app);
      const rawCount = appToolCount(app);
      const count =
        typeof rawCount === "number" &&
        Number.isFinite(rawCount) &&
        rawCount > 0
          ? rawCount
          : null;
      if (count === null) hasUnknownTools = true;
      connectedApps.push({
        id: app.id,
        name: app.name,
        serverIds: (app.servers || [])
          .map((srv) => srv?.server_id || srv?.id)
          .filter(Boolean),
        toolCount: count,
        scope: appScope,
      });
      if (appScope === CONNECTION_SCOPES.PERSONAL) {
        personalCount += 1;
        if (count !== null) personalTools += count;
      } else {
        workspaceCount += 1;
        if (count !== null) workspaceTools += count;
      }
    }
    return {
      all: personalCount + workspaceCount,
      personalCount,
      workspaceCount,
      personalTools,
      workspaceTools,
      hasUnknownTools,
      connectedApps,
    };
  }, [apps, readinessByApp]);
  // The connected apps' tool counts, then each saved server's as the gateway
  // reports it: a server added by hand is no app. A server with no count in
  // the status stays unknown.
  const mcpToolCounts = useMemo(
    () => [
      ...connectedSummary.connectedApps,
      ...(statusError ? [] : mcpStatus?.servers || []).map((row) => ({
        serverIds: [getMCPServerId(row)],
        toolCount: getMCPServerToolCount(row),
      })),
    ],
    [connectedSummary.connectedApps, mcpStatus, statusError],
  );
  const visible = useMemo(() => {
    if (scopeFilter === "all") return baseVisible;
    return baseVisible.filter(
      (app) =>
        isAppConnected(app, readinessByApp) &&
        resolveConnectionScope(app) === scopeFilter,
    );
  }, [baseVisible, scopeFilter, readinessByApp]);
  const connectedCount = confirmedAppCount(apps, confirmed);
  const needsSignInCount = apps.filter(needsSignIn).length;
  const hasSavedConnections = [...readinessByApp.values()].some((entry) =>
    entry.methods.some((method) => method.savedSetup),
  );
  const openApp =
    apps.find(
      (app) => app.id === linkedId || app.variantIds?.includes(linkedId),
    ) || null;
  const fallbackHold =
    !openApp &&
    (holds.find((hold) => hold.appSlug === linkedId) ||
      heldServers.get(visibleLanding.serverId) ||
      (!hasApp &&
        !visibleLanding.serverId &&
        holds.find(
          (hold) =>
            hold.operationId !== dismissedHiddenRemoval &&
            !apps.some((app) => app.id === hold.appSlug),
        )));
  const lastNoticeLink = useRef(linkedId);
  useEffect(() => {
    if (lastNoticeLink.current !== linkedId && invalid) dismissInvalid();
    lastNoticeLink.current = linkedId;
  }, [dismissInvalid, invalid, linkedId]);
  const checkHiddenRemoval = async (record, decideFresh = false) => {
    if (decideFresh && !clearRemovalHold(record, { explicit: true })) return;
    const scope = `${record.viewerNamespace}:${record.orgId}:${record.appSlug}`;
    if (decideFresh)
      setHiddenFresh({ scope, serverIds: record.serverIds, pending: true });
    setCheckingRemoval(true);
    try {
      await refreshRemoval({ orgId: record.orgId, appId: record.appSlug });
      if (decideFresh) setHiddenFresh({ scope, serverIds: record.serverIds });
    } catch {
      if (decideFresh)
        setHiddenFresh({ scope, serverIds: record.serverIds, failed: true });
    } finally {
      setCheckingRemoval(false);
    }
  };
  // Server id -> the app's name, kept for the visit: "Your accounts" names an
  // app by its name even after a disconnect removed its server from the
  // catalog.
  const appNames = useRef({});
  const appVendors = useRef({});
  const namesScope = useRef(ownRemovalScope);
  if (namesScope.current !== ownRemovalScope) {
    namesScope.current = ownRemovalScope;
    appNames.current = {};
    appVendors.current = {};
  }
  for (const app of apps) {
    // A catalog app's server carries the app's id.
    appNames.current[app.id] = app.name;
    appVendors.current[app.id] = app.vendor?.name || app.name;
    for (const server of app.servers || []) {
      if (server?.server_id) {
        appNames.current[server.server_id] = app.name;
        appVendors.current[server.server_id] = app.vendor?.name || app.name;
      }
    }
  }

  const hasNativeCatalog = useMemo(
    () =>
      apps.some((app) => {
        const provider = currentProvider(app);
        return (
          app.one_click === true ||
          Boolean(app.one_click_mode) ||
          app.instant === true ||
          provider?.kind === "rest_openapi" ||
          (provider?.kind === "vendor_mcp" &&
            typeof provider?.catalog_ref === "string" &&
            /@2026\.12\./.test(provider.catalog_ref))
        );
      }),
    [apps],
  );

  // A sign-in's callback page returns here with ?app=<id>&signin=<reason>:
  // read the catalog and the person's accounts again, say what happened once
  // and spend the reason, so a reload does not say it again.
  const refreshConnectorState = useRefreshConnectorState();
  const returnScope = JSON.stringify([orgId, viewerId, linkedId]);
  const [signInReturn, setSignInReturn] = useState(null);
  const consumedReturn = useRef(null);
  useEffect(() => {
    setSignInReturn((current) =>
      current?.scope === returnScope ? current : null,
    );
  }, [returnScope]);
  useEffect(() => {
    const hasBinding = searchParams.has(BINDING_PARAM);
    const outcome = !isLoading
      ? catalogSignInReturn(searchParams, {
          released: oauthSignInReleased && catalog,
          appName: openApp?.name,
        })
      : null;
    if (!hasBinding && !outcome) return;
    const next = outcome?.next || new URLSearchParams(searchParams);
    // Spend both one-use inputs in one replace, preserving app and filters.
    if (hasBinding) {
      setLanding({
        serverId: searchParams.get(CONNECT_PARAM) || null,
        binding: searchParams.get(BINDING_PARAM) || null,
      });
      next.delete(BINDING_PARAM);
    }
    if (outcome && consumedReturn.current !== location.key) {
      consumedReturn.current = location.key;
      const notice = outcome.notice;
      if (
        outcome.reason === "saved" &&
        linkedId &&
        hasNativeCatalog &&
        !heldAppIds.has(linkedId)
      ) {
        enqueueSnackbar(
          notice?.message || `${openApp?.name || linkedId} connected.`,
          { variant: "success" },
        );
        refreshConnectorState().catch(() => {});
        navigate(paths.dashboard.gateway.connectorDetail(linkedId), {
          replace: true,
        });
        return;
      }
      if (notice && !heldAppIds.has(linkedId)) {
        const checking = Boolean(
          openApp && notice.message === SIGN_IN_STORAGE_UNCHECKED,
        );
        const record = {
          scope: returnScope,
          reason: outcome.reason,
          notice,
          checking,
        };
        setSignInReturn(record);
        if (openApp) {
          const settle = () =>
            setSignInReturn((current) =>
              current === record ? { ...record, checking: false } : current,
            );
          refreshConnectorState().then(settle, settle);
        }
      }
    }
    replaceSearch(next);
  }, [
    catalog,
    hasNativeCatalog,
    heldAppIds,
    linkedId,
    isLoading,
    location.key,
    navigate,
    oauthSignInReleased,
    openApp,
    returnScope,
    searchParams,
    replaceSearch,
    refreshConnectorState,
  ]);
  const currentReturn =
    oauthSignInReleased && signInReturn?.scope === returnScope
      ? signInReturn
      : null;
  const openingReturn = Boolean(
    oauthSignInReleased &&
      linkedId &&
      isLoading &&
      searchParams.has(SIGN_IN_PARAM),
  );

  // Prepare one safe predecessor for a direct entry, including one reached
  // from another Console route. Never copy the single-use values into it.
  useEffect(() => {
    const entry = window.history.state;
    if (
      !canonical ||
      !hasApp ||
      origin ||
      mcpOff ||
      catalogOff ||
      searchParams.has(SIGN_IN_PARAM) ||
      searchParams.has(BINDING_PARAM) ||
      !Number.isInteger(entry?.idx) ||
      (entry.key || "default") !== entryKey ||
      window.location.pathname !== pathname ||
      window.location.search !== search
    )
      return;
    const base = new URLSearchParams(searchParams);
    base.delete(APP_PARAM);
    navigate(
      { pathname, search: base.toString(), hash },
      { replace: true, state },
    );
    navigate(
      { pathname, search, hash },
      {
        state: {
          ...state,
          [ORIGIN]: { pathname, baseIndex: entry.idx, id: null },
        },
      },
    );
  }, [
    canonical,
    catalogOff,
    entryKey,
    hasApp,
    hash,
    mcpOff,
    navigate,
    origin,
    pathname,
    search,
    searchParams,
    state,
  ]);

  const publicKey = filterKey(filters);
  useEffect(() => {
    if (hasApp) {
      previousDrawer.current = origin ?? {};
      return;
    }
    const previous = previousDrawer.current;
    if (!previous) return;
    previousDrawer.current = null;
    const category = pendingCategory.current;
    pendingCategory.current = null;
    if (category) {
      const next = new URLSearchParams(searchParams);
      next.set("category", category);
      replaceSearch(next);
    }
    const restoredRow =
      !category &&
      previous.publicKey === publicKey &&
      previous.pathname === pathname &&
      previous.baseIndex === window.history.state?.idx;
    setReturnRequest(restoredRow ? previous : { id: null });
  }, [hasApp, origin, pathname, publicKey, replaceSearch, searchParams]);

  // Let the drawer release its scroll lock and AG Grid settle the rows first.
  // Offset writes run once; focus follows after virtual rows have rendered.
  const waitingForReturnRows = Boolean(isLoading && returnRequest?.id);
  useEffect(() => {
    if (!returnRequest || hasApp || waitingForReturnRows) return undefined;
    let frame;
    const restore = () => {
      if (detailPaper.current?.isConnected) {
        frame = window.requestAnimationFrame(restore);
        return;
      }
      catalogPagePosition(catalogBody.current, returnRequest.page ?? null);
      gridNavigation.current?.restore(returnRequest.grid);
      frame = window.requestAnimationFrame(() => {
        if (!gridNavigation.current?.focus(returnRequest.id)) {
          const searchBox =
            filterBarRef.current?.querySelector('input[type="text"]');
          const target =
            searchBox ??
            catalogBody.current?.querySelector("h2") ??
            catalogBody.current
              ?.closest('[data-testid="integrations-page"]')
              ?.querySelector("h1");
          if (target && !searchBox) target.tabIndex = -1;
          target?.focus({ preventScroll: true });
        }
        setReturnRequest(null);
      });
    };
    frame = window.requestAnimationFrame(restore);
    return () => window.cancelAnimationFrame(frame);
  }, [hasApp, returnRequest, waitingForReturnRows]);

  const clearFilters = () => {
    setScopeFilter("all");
    setActiveIntent(null);
    setOneClickOnly(false);
    setInstantOnly(false);
    setTriggersOnly(false);
    setFilters({ ...INITIAL_FACETS, view: filters.view });
  };
  const close = () => {
    if (!hasApp) return;
    const entry = browserEntry();
    if (
      entry &&
      Number.isInteger(origin?.baseIndex) &&
      entry.idx === origin.baseIndex + 1
    ) {
      navigate(-1);
      return;
    }
    const next = new URLSearchParams(searchParams);
    next.delete(APP_PARAM);
    if (!origin) replaceSearch(next);
    else {
      const { [ORIGIN]: ignored, ...remaining } = state;
      replaceSearch(next, remaining);
    }
  };
  const requestClose = () => requestNavigation(close);
  const showCategory = (category) =>
    requestNavigation(() => {
      pendingCategory.current = category;
      close();
    });
  // Switches replace the drawer address, leaving its opener intact.
  const switchApp = (app) => {
    const next = new URLSearchParams(searchParams);
    next.set(APP_PARAM, app.id);
    replaceSearch(next);
  };
  const [requiresInputByApp, setRequiresInputByApp] = useState(() => new Map());
  useEffect(() => {
    setRequiresInputByApp((prev) => (prev.size ? new Map() : prev));
  }, [orgId, gatewayId]);
  const clearQuickConnectInput = useCallback((appId) => {
    setRequiresInputByApp((prev) => {
      if (!appId || !prev.has(appId)) return prev;
      const next = new Map(prev);
      next.delete(appId);
      return next;
    });
  }, []);

  const openDrawerRef = useRef(null);
  const openDrawer = (app) =>
    requestNavigation(() => {
      if (hasApp) {
        switchApp(app);
        return;
      }
      const position = {
        pathname,
        baseIndex: browserEntry()?.idx ?? null,
        id: app.id,
        publicKey,
        page: catalogPagePosition(catalogBody.current),
        grid: gridNavigation.current?.capture() ?? null,
      };
      gridNavigation.current?.dismiss();
      const params = writeConnectorFilters(new URLSearchParams(), filters);
      params.set(APP_PARAM, app.id);
      navigate(
        { pathname, search: params.toString(), hash },
        { state: { [ORIGIN]: position } },
      );
    });
  openDrawerRef.current = openDrawer;

  const {
    quickConnect,
    connectingAppId,
    redirectingApp,
    dismissRedirectOverlay,
    recentlyConnected,
    clearRecentlyConnected,
    pruneConfirmedConnections,
  } = useQuickConnect(gatewayId, {
    onConnected: ({ app, result }) => {
      clearQuickConnectInput(app.id);
      const message =
        result?.gateway_synced === false
          ? `${app.name}: Saved, waiting for gateway.`
          : result?.gateway_warning
            ? `${app.name} connected. ${result.gateway_warning}`
            : `${app.name} connected and ready.`;
      if (hasNativeCatalog) {
        enqueueSnackbar(message, { variant: "success" });
        navigate(paths.dashboard.gateway.connectorDetail(app.id));
        return;
      }
      if (hasApp) {
        notify(message, { variant: "success", kind: "connected" });
      } else {
        enqueueSnackbar(message, {
          variant: "success",
          action: () => (
            <Button
              size="small"
              color="inherit"
              data-testid={`toast-try-tool-${app.id}`}
              onClick={() => openDrawerRef.current?.(app)}
            >
              Try a tool
            </Button>
          ),
        });
      }
    },
    onRequiresInput: ({ app, result }) => {
      if (result) {
        setRequiresInputByApp((prev) => {
          const next = new Map(prev);
          next.set(app.id, result);
          return next;
        });
      }
      openDrawerRef.current?.(app);
    },
    onError: ({ message }) => {
      notify(message, { variant: "error" });
    },
  });
  const recentlyConnectedIds = useMemo(
    () => new Set(recentlyConnected.keys()),
    [recentlyConnected],
  );

  // Prune optimistic `recentlyConnected` once catalog refetch confirms the
  // connection (or removal begins), preventing stale banners and double counts.
  const confirmedAppIdSet = useMemo(() => {
    const set = new Set();
    for (const app of apps) {
      if (confirmed(app) || isAppHeld(app)) {
        set.add(app.id);
      }
    }
    return set;
  }, [apps, confirmed, isAppHeld]);
  useEffect(() => {
    pruneConfirmedConnections(confirmedAppIdSet);
  }, [confirmedAppIdSet, pruneConfirmedConnections]);

  const unconfirmedRecentCount = useMemo(() => {
    let extra = 0;
    for (const id of recentlyConnectedIds) {
      if (!confirmedAppIdSet.has(id)) extra += 1;
    }
    return extra;
  }, [confirmedAppIdSet, recentlyConnectedIds]);

  const open = (app) => {
    const goManaged =
      hasNativeCatalog &&
      !isAppHeld(app) &&
      (confirmed(app) ||
        recentlyConnectedIds.has(app.id) ||
        isAppConnected(app, readinessByApp));
    if (goManaged) {
      requestNavigation(() =>
        navigate(paths.dashboard.gateway.connectorDetail(app.id)),
      );
      return;
    }
    openDrawer(app);
  };
  const handleTryTool = useCallback(
    (app) => {
      if (hasNativeCatalog && !isAppHeld(app)) {
        requestNavigation(() =>
          navigate(paths.dashboard.gateway.connectorDetail(app.id)),
        );
        return;
      }
      openDrawerRef.current?.(app);
    },
    [hasNativeCatalog, isAppHeld, navigate, requestNavigation],
  );

  const hasQuery = Boolean(filters.search.trim());
  const hasFacets = Boolean(
    filters.category ||
      filters.auth ||
      filters.availability ||
      activeIntent ||
      oneClickOnly ||
      instantOnly ||
      triggersOnly ||
      scopeFilter !== "all",
  );
  const showFilters = !isLoading && !failed && apps.length > 0;
  const isCatalogComplete = Boolean(
    catalogComplete && data?._partial !== true && !catalogLoadingMore,
  );
  const effectiveSort = sortMode ?? (hasNativeCatalog ? "popular" : "az");

  const {
    categoryCounts,
    oneClickCount,
    instantCount,
    triggersCount,
  } = useMemo(() => {
    const catMap = new Map();
    let oneClick = 0;
    let instant = 0;
    let triggers = 0;
    for (const app of scoped) {
      if (isOneClickApp(app)) oneClick += 1;
      if (isInstantApp(app)) instant += 1;
      if (hasTriggers(app)) triggers += 1;
      const seenCats = new Set();
      for (const cid of categoryIds(app)) {
        if (!seenCats.has(cid)) {
          seenCats.add(cid);
          catMap.set(cid, (catMap.get(cid) || 0) + 1);
        }
      }
    }
    return {
      categoryCounts: catMap,
      oneClickCount: oneClick,
      instantCount: instant,
      triggersCount: triggers,
    };
  }, [scoped]);

  const filteredVisible = useMemo(() => {
    let list = visible;
    if (activeIntent) {
      list = rankForTaskIntent(
        list.filter((app) => matchesTaskIntent(app, activeIntent)),
        activeIntent,
      );
    }
    if (oneClickOnly) {
      list = list.filter((app) => isOneClickApp(app));
    }
    if (instantOnly) {
      list = list.filter((app) => isInstantApp(app));
    }
    if (triggersOnly) {
      list = list.filter((app) => hasTriggers(app));
    }
    if (!hasQuery && !activeIntent) {
      list = sortCatalogApps(list, effectiveSort, {
        confirmed: (app) => confirmed(app) || recentlyConnectedIds.has(app.id),
      });
    }
    return list;
  }, [
    visible,
    activeIntent,
    oneClickOnly,
    instantOnly,
    triggersOnly,
    hasQuery,
    effectiveSort,
    confirmed,
    recentlyConnectedIds,
  ]);

  const countText = appCountText({
    total: apps.length,
    shown: filteredVisible.length,
    filtered: hasQuery || hasFacets || filters.view !== "all",
    complete: isCatalogComplete,
  });
  const totalTools = useMemo(() => totalCatalogTools(apps), [apps]);
  const catalogCounts = useMemo(
    () => (showFilters ? summarizeCatalogVariantCounts(apps) : null),
    [apps, showFilters],
  );
  const tierShared =
    !hasNativeCatalog &&
    filteredVisible.length > 1 &&
    filteredVisible.every((app) => effectiveTier(currentProvider(app)) === "listed");
  const connectedEmpty = filters.view === "connected" && connectedCount === 0;
  const needsSignInEmpty =
    filters.view === "needs-sign-in" && needsSignInCount === 0;
  const serverSearching = Boolean(
    hasQuery &&
      !catalogComplete &&
      (serverSearchRead.isLoading || serverSearchRead.isFetching),
  );
  const noMatch =
    !connectedEmpty &&
    !needsSignInEmpty &&
    !serverSearching &&
    apps.length > 0 &&
    filteredVisible.length === 0;
  const showSidebarRail = showFilters && hasNativeCatalog && layout === "grid";
  const showDiscoveryStrips =
    showFilters &&
    hasNativeCatalog &&
    filters.view === "all" &&
    !hasQuery &&
    !hasFacets;
  const addressProblem =
    canonical &&
    hasApp &&
    !fallbackHold &&
    (addressFailed || (!openApp && failed) || (!openApp && isError)
      ? "error"
      : checkingAddress ||
          (!openApp &&
            (isLoading || catalogFetching || catalogPaused || statusPending))
        ? "loading"
        : !openApp && data
          ? "missing"
          : null);
  const showCustom = canEdit && showFilters && !noMatch;
  const offerHandoff =
    !canEdit && catalogConnect && connectorsOff && filteredVisible.length > 0;

  // A previous visit's persisted hold cannot say the switch is "still" on.
  const [removalScope, setRemovalScope] = useState(null);
  const currentRemovalScope = JSON.stringify([orgId, gatewayId, viewerId]);
  const reportRemoval = () => {
    if (openApp?.id) clearRecentlyConnected(openApp.id);
    setRemovalScope(currentRemovalScope);
  };
  const switchCopy =
    mcpSwitch.state === "on"
      ? removalScope === currentRemovalScope
        ? "Connectors are still on for this organization."
        : "Connectors are on for this organization."
      : mcpSwitch.state === "unread" && !hasUncheckedSaved
        ? "We could not check whether connectors are on."
        : null;
  const uncheckedCopy =
    hasUncheckedSaved && !connectorsOff
      ? "The gateway has not confirmed access for saved connections."
      : null;
  const pageRemovalNotice = (
    <>
      {!openApp && invalid && (
        <Alert severity="info" onClose={dismissInvalid}>
          {NO_REMOVAL_STATUS}
        </Alert>
      )}
      {fallbackHold && !isLoading && (
        <RemovalHoldNotice
          hold={fallbackHold}
          appName={appNames.current[fallbackHold.appSlug]}
          absent={
            catalogRead.isSuccess &&
            !catalogRead.isFetching &&
            !data?.apps?.some((entry) => entry.id === fallbackHold.appSlug)
          }
          checking={checkingRemoval}
          onCheck={canEdit ? () => checkHiddenRemoval(fallbackHold) : undefined}
          onSetUpAgain={
            canEdit &&
            !(
              fallbackHold.gatewaySynced === true &&
              Number.isFinite(fallbackHold.removalVersion)
            ) &&
            fallbackHold.ownCleanup !== "pending"
              ? () => checkHiddenRemoval(fallbackHold, true)
              : undefined
          }
          onClose={() => {
            if (hasApp) requestClose();
            else {
              setDismissedHiddenRemoval(fallbackHold.operationId);
              setLanding({ serverId: null, binding: null });
            }
          }}
        />
      )}
    </>
  );
  // The page is closed where the gateway does not serve MCP, and every MCP
  // address leads here: servers saved in the organization's config stay below
  // it, so an Owner or Admin can still check, change or remove them.
  const savedServers = mcpStatus?.servers?.length > 0 && (
    <Box sx={{ mt: 3, display: "flex", flexDirection: "column", gap: 1.5 }}>
      <Typography component="h2" typography="s1">
        {MCP_SAVED_SERVERS}
      </Typography>
      <ServersTab
        gatewayId={gatewayId}
        runtimeOff={mcpOff || hostedSurfaceClosed}
      />
    </Box>
  );
  // Not after the gateway has said that it serves MCP: returning here would
  // unmount the open tab with whatever is typed in it.
  if (
    hostedDeployment &&
    !isMCPRuntimeKnownOn(mcpStatus) &&
    (statusError || mcpStatus?.reason === "gateway_unreachable")
  ) {
    return (
      <GatewayPageFrame
        adminNotice
        title="Connectors"
        description={description}
        testId="integrations-page"
      >
        {pageRemovalNotice}
        <ConnectorsUnavailableState
          title={HOSTED_UNAVAILABLE_TITLE}
          reason={HOSTED_UNKNOWN_MESSAGE}
          onRetry={() => statusRead.refetch?.()}
        />
        {savedServers}
      </GatewayPageFrame>
    );
  }
  if (mcpOff || catalogOff || !catalog) {
    return (
      <GatewayPageFrame
        adminNotice
        title="Connectors"
        description={description}
        testId="integrations-page"
      >
        {pageRemovalNotice}
        {hostedDeployment ? (
          <ConnectorsUnavailableState
            title={HOSTED_UNAVAILABLE_TITLE}
            purpose={CONNECTORS_PURPOSE}
            reason={HOSTED_UNAVAILABLE_MESSAGE}
          />
        ) : (
          <ConnectorsUnavailableState
            title={DEPLOYMENT_UNAVAILABLE}
            purpose={CONNECTORS_PURPOSE}
            reason={mcpOff ? MCP_OFF_REASON : SERVICE_OFF_REASON}
            guideHref={mcpOff && canEdit ? MCP_SETUP_GUIDE : undefined}
          />
        )}
        {savedServers}
      </GatewayPageFrame>
    );
  }

  let body;
  if (failed) {
    body = (
      <GatewayEmptyState
        icon="integrations"
        variant="error"
        title="Apps could not be loaded"
        titleComponent="h2"
        description="Try loading the catalog again."
        actionLabel="Try again"
        onAction={() => (statusError ? statusRead.refetch?.() : refetch())}
        sx={EMPTY_SX}
      />
    );
  } else if (isLoading) {
    body = (
      <Box sx={{ minHeight: 240 }} data-testid="integrations-loading-skeleton">
        <ContentSkeleton
          variant="rows"
          rows={6}
          label="Loading apps"
          role="status"
        />
      </Box>
    );
  } else if (connectedEmpty || needsSignInEmpty) {
    body = (
      <GatewayEmptyState
        icon="integrations"
        title={
          connectedEmpty
            ? "No confirmed connections"
            : "No apps waiting for sign-in"
        }
        titleComponent="h2"
        description={
          connectedEmpty
            ? [uncheckedCopy, switchCopy].filter(Boolean).map((text) => (
                <Box component="span" display="block" key={text}>
                  {text}
                </Box>
              ))
            : "The catalog does not show any app you can sign in to now."
        }
        actionLabel="Browse all apps"
        onAction={() => selectView("all")}
        sx={EMPTY_SX}
      />
    );
  } else if (apps.length === 0) {
    body = (
      <GatewayEmptyState
        icon="integrations"
        title="No apps to connect yet"
        titleComponent="h2"
        description={
          canEdit
            ? "You can add an MCP server by its URL."
            : "An admin can add an MCP server by its URL."
        }
        actionLabel={canEdit ? "Add a custom MCP server" : "Request an app"}
        onAction={canEdit ? () => navigate(CUSTOM_SERVER_HREF) : undefined}
        sx={EMPTY_SX}
      />
    );
    if (!canEdit) {
      body = (
        <>
          {body}
          <PageLink
            color="text.link"
            href={requestAppHref()}
            target="_self"
            sx={{ ...INLINE_ACTION_SX, alignSelf: "center" }}
          >
            Request an app
          </PageLink>
        </>
      );
    }
  } else if (serverSearching && filteredVisible.length === 0) {
    body = (
      <Box sx={{ minHeight: 160 }}>
        <ContentSkeleton
          variant="rows"
          rows={4}
          label="Searching apps"
          role="status"
        />
      </Box>
    );
  } else if (noMatch) {
    const suggestion = catalogCorrection(scoped, filters, readiness);
    const reset = hasQuery
      ? hasFacets
        ? "Clear search and filters"
        : "Clear search"
      : "Clear filters";
    body = (
      <GatewayEmptyState
        variant="no-results"
        sx={EMPTY_SX}
        title="No apps match"
        titleComponent="h2"
        description={
          <>
            Try another search or change a filter.
            <Box
              component="span"
              sx={{
                mt: 1,
                display: "flex",
                justifyContent: "center",
                flexWrap: "wrap",
                gap: 1,
              }}
            >
              {suggestion && (
                <Button
                  variant="outlined"
                  size="small"
                  sx={INLINE_ACTION_SX}
                  onClick={() => {
                    setFilters((current) => ({
                      ...current,
                      search: suggestion,
                    }));
                    filterBarRef.current
                      ?.querySelector('input[type="text"]')
                      ?.focus();
                  }}
                >
                  Did you mean {suggestion}?
                </Button>
              )}
              <Button
                variant="outlined"
                size="small"
                onClick={clearFilters}
                sx={INLINE_ACTION_SX}
              >
                {reset}
              </Button>
              <PageLink
                color="text.link"
                href={requestAppHref(filters.search)}
                target="_self"
                sx={INLINE_ACTION_SX}
              >
                {hasQuery ? "Request this app" : "Request an app"}
              </PageLink>
              {canEdit && (
                <PageLink
                  color="text.link"
                  to={CUSTOM_SERVER_HREF}
                  sx={INLINE_ACTION_SX}
                >
                  Add a custom MCP server
                </PageLink>
              )}
            </Box>
          </>
        }
      />
    );
  } else {
    body = (
      <IntegrationsGrid
        removalHeld={heldAppIds}
        apps={filteredVisible}
        readinessByApp={readinessByApp}
        canConnect={canEdit && catalogConnect}
        canCustomServer={canEdit}
        switchState={mcpSwitch.state}
        unsignedApps={unsignedApps}
        featured={
          layout === "list" &&
          canEdit &&
          catalogConnect &&
          filters.view === "all" &&
          !hasQuery &&
          !hasFacets
        }
        search={filters.search}
        navigationRef={gridNavigation}
        drawerOpen={hasApp}
        tierShared={tierShared}
        layout={layout}
        readyLabel={hasNativeCatalog}
        preserveOrder={hasNativeCatalog && effectiveSort !== "az"}
        onOpen={open}
        onOpenUsage={openConnectorUsage}
        onQuickConnect={canEdit && catalogConnect ? quickConnect : undefined}
        onTryTool={handleTryTool}
        connectingAppId={connectingAppId}
        recentlyConnectedIds={recentlyConnectedIds}
      />
    );
  }

  const connectorCountSuffix =
    catalogCounts && catalogCounts.total > 0
      ? isCatalogComplete
        ? ` (${catalogCounts.total.toLocaleString()})`
        : ` (${catalogCounts.total.toLocaleString()}+)`
      : "";
  const connectorsInnerTab =
    activeSub === "workspace" ? "workspace" : "marketplace";

  return (
    <GatewayPageFrame
      adminNotice
      title="Connectors & MCP"
      description={formatHubSubtitle(catalogCounts, {
        complete: isCatalogComplete,
      })}
      testId="integrations-page"
      actions={
        <Box
          sx={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            gap: 1,
          }}
        >
          {/* Universal MCP exposes connected apps, so it is not offered
              while connectors or the MCP runtime are off. */}
          {!connectorsOff &&
            !mcpOff &&
            !hostedSurfaceClosed &&
            apps.length > 0 && (
              <Button
                variant="contained"
                color="primary"
                onClick={() => setUniversalMcpOpen(true)}
                data-testid="open-universal-mcp-btn"
                startIcon={<GatewayIcon name="mcp" size={14} />}
                sx={{ whiteSpace: "nowrap" }}
              >
                Connect via MCP
              </Button>
            )}
          {!hostedSurfaceClosed && (
            <>
              <Tooltip title="More actions">
                <IconButton
                  aria-label="More connector actions"
                  aria-haspopup="menu"
                  aria-expanded={Boolean(moreAnchorEl)}
                  onClick={(e) => setMoreAnchorEl(e.currentTarget)}
                  data-testid="connectors-more-actions-btn"
                  size="small"
                >
                  <Iconify icon="solar:menu-dots-bold" width={16} />
                </IconButton>
              </Tooltip>
              <Menu
                anchorEl={moreAnchorEl}
                open={Boolean(moreAnchorEl)}
                onClose={() => setMoreAnchorEl(null)}
                anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                transformOrigin={{ vertical: "top", horizontal: "right" }}
              >
                <MenuItem
                  onClick={() => {
                    setMoreAnchorEl(null);
                    setRouterOpen(true);
                  }}
                  data-testid="open-tool-router-btn"
                >
                  <ListItemIcon>
                    <GatewayIcon name="routing" size={16} />
                  </ListItemIcon>
                  <ListItemText>Tool router &amp; Virtual MCP</ListItemText>
                </MenuItem>
                {showCustom && (
                  <MenuItem
                    component={RouterLink}
                    href={MCP_SERVERS_HREF}
                    onClick={() => setMoreAnchorEl(null)}
                    data-testid="custom-mcp-server-menu-item"
                  >
                    <ListItemIcon>
                      <GatewayIcon name="plus" size={16} />
                    </ListItemIcon>
                    <ListItemText>Custom MCP server</ListItemText>
                  </MenuItem>
                )}
              </Menu>
            </>
          )}
        </Box>
      }
    >
      {/* 5 Clean Top-Level Unified Connectors & MCP Tabs */}
      <Box
        sx={{
          borderBottom: 1,
          borderColor: "divider",
          minWidth: 0,
        }}
      >
        <CustomTabs
          value={activeHub}
          onChange={(_, nextHub) => selectHub(nextHub)}
          variant="scrollable"
          scrollButtons="auto"
          allowScrollButtonsMobile
          aria-label="Connectors and MCP views"
          data-testid="connectors-surface-tabs"
        >
          {HUB_TABS.map((t) => {
            const labelText =
              t.id === "connectors"
                ? `Connectors${connectorCountSuffix}`
                : t.label;
            const badgeCount = t.id === "security" ? pendingApprovals : 0;
            return (
              <Tab
                key={t.id}
                value={t.id}
                data-testid={`connectors-tab-${t.id}`}
                label={
                  <HubTabLabel
                    icon={t.icon}
                    labelText={labelText}
                    badgeCount={badgeCount}
                  />
                }
              />
            );
          })}
        </CustomTabs>
      </Box>

      {activeHub !== "connectors" ? (
        <Suspense
          fallback={<ContentSkeleton variant="rows" rows={6} label="Loading" />}
        >
          <UnifiedMcpHubPanels
            hub={activeHub}
            sub={activeSub}
            onSubChange={(nextSub) => selectHub(activeHub, nextSub)}
            onViewCallLogs={openConnectorCallLogs}
            gatewayId={gatewayId}
            mcpOff={mcpOff}
            pendingApprovals={pendingApprovals}
            onOpenUniversalMcp={() => setUniversalMcpOpen(true)}
            connectedSummary={connectedSummary}
          />
        </Suspense>
      ) : (
        <>
          <InnerPillSwitch
            ariaLabel="Connectors sub-views"
            items={[
              {
                id: "marketplace",
                label: `Marketplace${connectorCountSuffix}`,
              },
              {
                id: "workspace",
                label: "Workspace sync and webhooks",
              },
            ]}
            value={connectorsInnerTab}
            onChange={(nextSub) => selectHub("connectors", nextSub)}
          />

          {connectorsInnerTab === "workspace" ? (
            <Box data-testid="workspace-integrations-panel">
              <Suspense
                fallback={
                  <ContentSkeleton variant="rows" rows={6} label="Loading" />
                }
              >
                <WorkspaceIntegrationsList />
              </Suspense>
            </Box>
          ) : (
            <>
              {pageRemovalNotice}
              {openingReturn && (
                <ContentSkeleton
                  variant="rows"
                  rows={2}
                  role="status"
                  label={
                    openApp
                      ? `Opening ${openApp.name} in Connectors`
                      : "Opening your app in Connectors"
                  }
                />
              )}
              {currentReturn && !openApp && !isLoading && (
                <Alert severity="info">
                  {"We couldn't open this app in Connectors."}
                </Alert>
              )}

              {(showFilters || (connectedEmpty && !failed && !isLoading)) &&
                connectorsOff && (
                  <Box
                    sx={{ visibility: openApp ? "hidden" : "visible" }}
                    aria-hidden={openApp ? true : undefined}
                  >
                    <ConnectorsOffLine
                      canManage={canEdit}
                      canConnect={catalogConnect && usableCatalog}
                      oauthReleased={oauthSignInReleased}
                      offerHandoff={offerHandoff}
                      saved={mcpSwitch.saved}
                      hasSavedConnections={hasSavedConnections}
                    />
                  </Box>
                )}

              {showFilters && catalogWriteLimited && (
                <Alert severity="info" role="status">
                  {MCP_CONNECT_OFF_NOTICE}
                </Alert>
              )}

              {/* Hero Universal MCP Connect Banner */}
              {showFilters &&
                hasNativeCatalog &&
                !connectorsOff &&
                !mcpOff &&
                !hostedSurfaceClosed && (
                  <UniversalMcpHeroBanner
                    baseUrl={snippetBase}
                    connectedCount={connectedCount + unconfirmedRecentCount}
                    totalTools={
                      connectedSummary.personalTools +
                      connectedSummary.workspaceTools
                    }
                    clientOAuthEnabled={universalMcpClientOAuth}
                    onOpenModal={() => setUniversalMcpOpen(true)}
                  />
                )}

              {showFilters && (
                <IntegrationsFilterBar
                  containerRef={filterBarRef}
                  filters={filters}
                  onChange={changeFilters}
                  connectedCount={connectedCount}
                  needsSignInCount={
                    catalogConnect && oauthSignInReleased
                      ? needsSignInCount
                      : undefined
                  }
                  authOptions={authOptions}
                  categories={categories}
                  canConnect={catalogConnect}
                  searchPrimary={!offerHandoff}
                  countText={countText}
                  tierShared={tierShared}
                  layout={layout}
                  onLayoutChange={changeLayout}
                  onClearFilters={clearFilters}
                  scopeFilter={scopeFilter}
                  onScopeFilterChange={setScopeFilter}
                  scopeCounts={{
                    all: connectedSummary.all,
                    personal: connectedSummary.personalCount,
                    workspace: connectedSummary.workspaceCount,
                  }}
                  hideCategoryRow={showSidebarRail}
                  sortMode={hasNativeCatalog ? effectiveSort : undefined}
                  onSortChange={hasNativeCatalog ? setSortMode : undefined}
                  onAddCustomMcp={
                    showCustom && hasNativeCatalog
                      ? () => navigate(CUSTOM_SERVER_HREF)
                      : undefined
                  }
                  countAnnouncement={
                    noMatch ? "Search results: No apps match." : undefined
                  }
                />
              )}

              {/* Scalekit-beating Start-from-a-Task Intent Strip */}
              {showFilters &&
                hasNativeCatalog &&
                filters.view === "all" &&
                !hasQuery && (
                  <StartFromTaskStrip
                    apps={scoped}
                    activeIntent={activeIntent}
                    onSelectIntent={setActiveIntent}
                  />
                )}

              {/* Composio-beating Popular 1-Click + Instant Zero-Key Strips */}
              {showDiscoveryStrips && (
                <>
                  <PopularConnectorsStrip
                    apps={apps}
                    readinessByApp={readinessByApp}
                    recentlyConnectedIds={recentlyConnectedIds}
                    canConnect={canEdit && catalogConnect}
                    switchState={mcpSwitch.state}
                    connectingAppId={connectingAppId}
                    onOpen={open}
                    onQuickConnect={
                      canEdit && catalogConnect ? quickConnect : undefined
                    }
                    onTryTool={handleTryTool}
                  />
                  <InstantConnectorsStrip
                    apps={apps}
                    readinessByApp={readinessByApp}
                    recentlyConnectedIds={recentlyConnectedIds}
                    canConnect={canEdit && catalogConnect}
                    switchState={mcpSwitch.state}
                    connectingAppId={connectingAppId}
                    onOpen={open}
                    onQuickConnect={
                      canEdit && catalogConnect ? quickConnect : undefined
                    }
                    onTryTool={handleTryTool}
                    onViewAll={() => {
                      setInstantOnly(true);
                      setActiveIntent(null);
                    }}
                  />
                </>
              )}

              {/* Catalog Workspace: Left Category/Capability Filter Rail + Grid */}
              {showSidebarRail ? (
                <Box
                  sx={{
                    display: "flex",
                    flexDirection: { xs: "column", lg: "row" },
                    alignItems: "flex-start",
                    gap: 2,
                    minWidth: 0,
                  }}
                >
                  <CatalogFilterRail
                    categories={categories}
                    categoryCounts={categoryCounts}
                    totalCount={scoped.length}
                    selectedCategory={filters.category}
                    onSelectCategory={(category) =>
                      changeFilters({ ...filters, category })
                    }
                    oneClickOnly={oneClickOnly}
                    onToggleOneClick={setOneClickOnly}
                    oneClickCount={oneClickCount}
                    instantOnly={instantOnly}
                    onToggleInstant={setInstantOnly}
                    instantCount={instantCount}
                    triggersOnly={triggersOnly}
                    onToggleTriggers={setTriggersOnly}
                    triggersCount={triggersCount}
                    scopeFilter={scopeFilter}
                    onScopeFilterChange={setScopeFilter}
                    scopeCounts={{
                      all: connectedSummary.all,
                      personal: connectedSummary.personalCount,
                      workspace: connectedSummary.workspaceCount,
                    }}
                  />
                  <Box
                    ref={catalogBody}
                    sx={{ flex: 1, minWidth: 0, width: "100%" }}
                  >
                    {body}
                  </Box>
                </Box>
              ) : (
                <Box ref={catalogBody} sx={{ display: "contents" }}>
                  {body}
                </Box>
              )}

              {!failed && !isLoading && !mcpOff && upstreamOAuth && (
                <MyConnections
                  key={`${orgId}:${viewerId}`}
                  appVendors={appVendors.current}
                  accountScope={{ orgId, viewerId }}
                  onOwnRemoval={recordOwnRemoval}
                  connections={Array.isArray(ownRows) ? ownRows : []}
                  loading={myConnections.isLoading}
                  failed={myConnections.isError}
                  retrying={myConnections.isFetching}
                  stale={myConnections.isStale}
                  onRetry={() => myConnections.refetch()}
                  landing={visibleLanding}
                  onBindingSpent={spendBinding}
                  appNames={appNames.current}
                  readinessByServer={accountStatuses}
                  oauthSignInReleased={catalogConnect && oauthSignInReleased}
                  removalHeld={heldServers}
                />
              )}

              {showFilters && hasNativeCatalog && (
                <MarketplaceMetricsStrip
                  totalApps={apps.length}
                  uniqueApps={catalogCounts?.uniqueApps ?? apps.length}
                  connectableApps={catalogCounts?.connectable ?? apps.length}
                  connectionMethods={catalogCounts?.connectionMethods ?? 0}
                  readyConnectionMethods={
                    catalogCounts?.readyConnectionMethods ?? 0
                  }
                  verifiedCount={catalogCounts?.verified ?? 0}
                  totalTools={totalTools}
                  connectedCount={connectedCount}
                  upstreamOAuth={upstreamOAuth}
                  isComplete={isCatalogComplete}
                />
              )}
            </>
          )}
        </>
      )}

      {addressProblem && (
        <GatewayDetailDrawer
          open
          onClose={requestClose}
          returnLabel={BACK_TO_CONNECTORS}
          width={480}
          title={
            addressProblem === "missing"
              ? "App not found"
              : addressProblem === "error"
                ? "Apps could not be loaded"
                : "App details"
          }
        >
          {addressProblem === "missing" ? (
            <Typography>
              This app is not in the connector catalog you can see.
            </Typography>
          ) : addressProblem === "error" ? (
            <Alert
              severity="error"
              action={
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  onClick={() => {
                    if (addressFailed) {
                      setAddressRead(null);
                      setRetryAddress((count) => count + 1);
                    } else if (statusError) statusRead.refetch?.();
                    else refetch();
                  }}
                >
                  Try again
                </Button>
              }
            >
              Try loading the catalog again.
            </Alert>
          ) : (
            <ContentSkeleton
              variant="rows"
              rows={4}
              label="Loading app details"
              role="status"
            />
          )}
        </GatewayDetailDrawer>
      )}
      {!failed && !isLoading && catalog && (
        <AppDetailDrawer
          key={draftVersion}
          readyLabel={hasNativeCatalog}
          snippetBase={snippetBase}
          upstreamOAuth={upstreamOAuth}
          oauthSignInReleased={catalogConnect && oauthSignInReleased}
          readiness={readinessByApp.get(openApp?.id)}
          canStartSignIn={mcpSwitch.state === "on" && !runtimeBlocked}
          onRemovalConfirmed={reportRemoval}
          gatewayId={gatewayId}
          app={addressProblem ? null : openApp}
          paperRef={canonical ? detailPaper : undefined}
          returnLabel={canonical ? BACK_TO_CONNECTORS : undefined}
          returnFilters={filters}
          catalogRead={catalogRead}
          recoveredSetup={hiddenFresh}
          onRecoveredSetup={finishHiddenFresh}
          ownRead={myConnections}
          signInReturn={currentReturn}
          signInViewerId={viewerId}
          onCheckSignIn={refreshConnectorState}
          onAccountNeedsSignIn={setToolsRefusal}
          ownRemovalResults={ownRemovalResults}
          canManage={canEdit}
          canConnect={catalogConnect}
          catalogWriteLimited={catalogWriteLimited}
          onClose={requestClose}
          onKeyDraft={reportKey}
          onOAuthDraft={reportOAuth}
          onRequestSetupExit={requestNavigation}
          onCategory={showCategory}
          apps={apps}
          onOpenApp={(app) => requestNavigation(() => switchApp(app))}
          onOpenUsage={(app) =>
            requestNavigation(() => openConnectorUsage(app))
          }
          onQuickConnect={canEdit && catalogConnect ? quickConnect : undefined}
          connectingAppId={connectingAppId}
          recentlyConnectedIds={recentlyConnectedIds}
          recentlyConnectedEntry={
            openApp ? recentlyConnected.get(openApp.id) || null : null
          }
          onClearRecentlyConnected={clearRecentlyConnected}
          quickConnectInput={
            openApp ? requiresInputByApp.get(openApp.id) || null : null
          }
          onClearQuickConnectInput={clearQuickConnectInput}
        />
      )}
      {redirectingApp && (
        <BrandedRedirectOverlay
          app={redirectingApp.app}
          authorizeUrl={redirectingApp.authorizeUrl}
          onCancel={dismissRedirectOverlay}
        />
      )}
      <DiscardConnectorDraft
        kind={reviewKind}
        onKeepEditing={keepEditing}
        onDiscard={discard}
      />
      {routerOpen && (
        <Suspense fallback={null}>
          <ToolRouterDrawer
            open={routerOpen}
            onClose={() => setRouterOpen(false)}
            gatewayId={gatewayId}
            baseUrl={snippetBase}
            apps={apps}
            ownServers={universalMcpConfigQuery.data?.mcp?.virtual_servers}
            virtualServersEnabled={
              !mcpOff && releaseFeatures(statusRead).virtualServers
            }
            onSelectApp={(slug) => {
              setRouterOpen(false);
              const found = apps.find((item) => item.id === slug);
              if (found) open(found);
              else changeFilters({ ...filters, search: slug });
            }}
          />
        </Suspense>
      )}
      <UniversalMcpModal
        open={universalMcpOpen}
        onClose={() => setUniversalMcpOpen(false)}
        baseUrl={snippetBase}
        personalCount={connectedSummary.personalCount}
        workspaceCount={connectedSummary.workspaceCount}
        personalTools={connectedSummary.personalTools}
        workspaceTools={connectedSummary.workspaceTools}
        hasUnknownInventoryTools={connectedSummary.hasUnknownTools}
        mcpConfig={universalMcpConfigQuery.data?.mcp || null}
        mcpConfigLoading={Boolean(universalMcpConfigQuery.isPending)}
        mcpConfigError={Boolean(universalMcpConfigQuery.isError)}
        gatewayKeys={universalMcpKeysQuery.data || []}
        connectedApps={mcpToolCounts}
        virtualServersEnabled={
          !mcpOff && !releaseSwitchesOff(statusRead).virtualServers
        }
        onCreateVirtualServer={() => {
          setUniversalMcpOpen(false);
          setRouterOpen(true);
        }}
        clientOAuthEnabled={universalMcpClientOAuth}
        oauthMetadata={universalMcpOAuthMetadataQuery.data || null}
        oauthMetadataLoading={
          universalMcpClientOAuth && universalMcpOAuthMetadataQuery.isPending
        }
      />
    </GatewayPageFrame>
  );
}
