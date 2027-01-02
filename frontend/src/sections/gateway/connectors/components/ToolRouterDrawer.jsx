import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Divider from "@mui/material/Divider";
import FormControlLabel from "@mui/material/FormControlLabel";
import Switch from "@mui/material/Switch";
import Tab from "@mui/material/Tab";
import { CustomTabs } from "src/components/tabs/tabs";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { GatewayDetailDrawer } from "../../components/frame";
import { useMCPTools } from "../../mcp/hooks/useMCPConfig";
import ApprovalStoreNotice from "../../mcp/approvals/ApprovalStoreNotice";
import {
  CALLS_REFUSED,
  NO_APPROVAL_STORE,
} from "../../mcp/approvals/approvalStore";
import {
  classifyToolApproval,
  heldByName,
} from "../../mcp/virtual/approvalPolicy";
import { useMCPReleaseFeatures } from "../../mcp/hooks/useMCPReleaseFeatures";
import { GATEWAY_CONFIG_QUERY_KEY } from "../../providers/hooks/gatewayConfigCache";
import {
  appToolCount,
  isConnected,
  summarizeCatalogCounts,
} from "../catalog-model";
import { PARITY_APP_TOOLS as APP_TOOLS } from "../parity-tools-catalog.generated";
import {
  UNSERVED_REST_TOOL_CONNECTORS,
  buildVirtualMcpBundlePlan,
  routeCatalogTools,
  slugifyBundleName,
} from "../tool-router-client";
import { GATEWAY_MONO } from "../../utils/fonts";

const VIRTUAL_BUNDLES_URL = apiPath("/agentcc/connectors/virtual-bundles/");

const VIRTUAL_BUNDLES_KEY = "agentcc-virtual-bundles";

const NO_RULE = { require: "none" };
const ruleOf = (bundle) => {
  if (bundle?.approval?.require) return bundle.approval;
  return bundle?.require_approval_for_write ? { require: "write" } : NO_RULE;
};
const holdsWrites = (rule) => rule.require === "write";

// Which calls a saved approval rule holds.
function heldCalls(rule) {
  const listed = heldByName(rule).join(", ");
  if (rule.require === "listed") return `selected tools (${listed})`;
  const kind =
    rule.require === "write" ? "write and destructive" : "destructive";
  return `${kind} tools, ${listed ? `these tools (${listed}), ` : ""}and every tool on an unreviewed server`;
}
const sameRule = (one, other) =>
  one.require === other.require && heldCalls(one) === heldCalls(other);

// The tools a save closed or holds now, the first few by name. A name with a star
// stands for tools that it fits, not always for all of them.
const NAMED = 5;
function toolNames(names) {
  const more = names.length - NAMED;
  const first = names
    .slice(0, NAMED)
    .map((name) => (name.includes("*") ? `${name} (some or all)` : name))
    .join(", ");
  return more > 0 ? `${first} and ${more} more` : first;
}
// A name that an override gives, as a client sees it (vserver.Normalize).
const seenByAClient = (name) => name?.replace(/[^\w.-]/gu, "_");

const SAMPLE_QUERIES = [
  "Invoke AWS Lambda function and upload object to AWS S3",
  "Send an SMS notification via Twilio",
  "List Okta enterprise users and audit logs",
  "Query Jira issues and Confluence spaces",
  "Run Future AGI TraceAI standalone evaluation",
];

const QUICK_BUNDLE_APPS = [
  "aws-s3",
  "aws-lambda",
  "twilio",
  "shopify",
  "okta",
  "jira",
  "confluence",
  "zoho-crm",
  "quickbooks",
  "bamboohr",
  "openai",
  "anthropic",
  "brave-search",
  "future-agi-traceai",
];

function bundleSignature({ slug, connectors, mode, requireApprovalForWrite }) {
  return JSON.stringify({
    slug,
    connectors: [...connectors].sort(),
    mode,
    requireApprovalForWrite: Boolean(requireApprovalForWrite),
  });
}

export default function ToolRouterDrawer({
  open,
  onClose,
  onSelectApp,
  gatewayId = null,
  baseUrl,
  apps = null,
  ownServers = null,
  virtualServersEnabled = undefined,
}) {
  const queryClient = useQueryClient();
  const releaseFeatures = useMCPReleaseFeatures(gatewayId || "default");
  const virtualServersDisabled =
    virtualServersEnabled === false ||
    (virtualServersEnabled === undefined &&
      (releaseFeatures.off?.virtualServers === true ||
        releaseFeatures.shown?.virtualServers === false));
  const connectedServers = useMemo(() => {
    if (!Array.isArray(apps)) return [];
    const seen = new Set();
    const out = [];
    for (const app of apps) {
      if (!app || (!isConnected(app) && !(app.servers || []).length)) continue;
      for (const srv of app.servers || []) {
        const sid = srv?.server_id || app.id;
        if (!sid || seen.has(sid)) continue;
        seen.add(sid);
        const trustedRaw =
          srv?.trusted_annotations !== undefined
            ? srv.trusted_annotations
            : srv?.trustedAnnotations;
        out.push({
          id: sid,
          label: app.name ? `${app.name} (${sid})` : sid,
          connected: true,
          trustedAnnotations: trustedRaw === true,
        });
      }
    }
    return out;
  }, [apps]);

  const initialSelectedApps = useMemo(() => {
    if (connectedServers.length > 0) {
      return connectedServers.slice(0, 5).map((s) => s.id);
    }
    return ["aws-s3", "aws-lambda", "twilio", "future-agi-traceai"];
  }, [connectedServers]);

  const [tab, setTab] = useState("router");
  const [query, setQuery] = useState(SAMPLE_QUERIES[0]);
  const [readOnlyOnly, setReadOnlyOnly] = useState(false);
  const [bundleName, setBundleName] = useState("enterprise-agent-bundle");
  // What the person chose, and for which saved bundle (null: a new one).
  const [draft, setDraft] = useState({});
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState(null);
  const [savedBundle, setSavedBundle] = useState(null);
  const [copied, setCopied] = useState(false);

  const liveToolsQuery = useMCPTools(gatewayId || "default", {
    enabled: Boolean(
      open && tab === "virtual-mcp" && connectedServers.length > 0,
    ),
    meta: { errorHandled: true },
  });

  // The bundles that are saved already: a save under one of their names
  // changes that bundle, so the form starts from what it has.
  const bundlesKey = [VIRTUAL_BUNDLES_KEY, gatewayId || "default"];
  const savedBundlesQuery = useQuery({
    queryKey: bundlesKey,
    queryFn: async () => {
      const { data } = await axios.get(VIRTUAL_BUNDLES_URL);
      const bundles = data?.result?.bundles;
      return Array.isArray(bundles) ? bundles : [];
    },
    enabled: Boolean(open && tab === "virtual-mcp" && !virtualServersDisabled),
    retry: 1,
    meta: { errorHandled: true },
  });

  const connectorToolCounts = useMemo(() => {
    const counts = new Map();
    if (Array.isArray(apps)) {
      for (const app of apps) {
        if (!app) continue;
        const appCount = appToolCount(app);
        for (const srv of app.servers || []) {
          const sid = srv?.server_id || app.id;
          if (!sid) continue;
          const srvCount =
            Array.isArray(srv?.tools) && srv.tools.length > 0
              ? srv.tools.length
              : Number.isFinite(srv?.tool_count) && srv.tool_count > 0
                ? Number(srv.tool_count)
                : appCount > 0
                  ? appCount
                  : 0;
          if (srvCount > 0) {
            counts.set(sid, srvCount);
          }
        }
      }
    }
    const rawTools = liveToolsQuery.data;
    const toolList = Array.isArray(rawTools)
      ? rawTools
      : Array.isArray(rawTools?.tools)
        ? rawTools.tools
        : [];
    if (toolList.length > 0) {
      const byServer = new Map();
      for (const tool of toolList) {
        const sid = tool?.server_id || tool?.server;
        if (!sid) continue;
        byServer.set(sid, (byServer.get(sid) || 0) + 1);
      }
      for (const [sid, count] of byServer.entries()) {
        if (count > 0) counts.set(sid, count);
      }
    }
    return counts;
  }, [apps, liveToolsQuery.data]);

  const bundleSlug = useMemo(() => slugifyBundleName(bundleName), [bundleName]);

  // The server writes a name with hyphens only.
  const storedBundle = savedBundlesQuery.data?.find(
    (bundle) => bundle.slug === bundleSlug.replace(/_/g, "-"),
  );
  const storedSlug = storedBundle?.slug ?? null;
  const chosen = draft.bundle === storedSlug ? draft : {};
  const choose = (choice) =>
    setDraft({ ...chosen, bundle: storedSlug, ...choice });
  const selectedApps =
    chosen.apps ?? storedBundle?.members ?? initialSelectedApps;
  const bundleMode =
    chosen.mode ?? (storedBundle?.mode === "direct" ? "direct" : "router");
  const storedRule = ruleOf(storedBundle);
  const storedHoldsWrites = holdsWrites(storedRule);
  // Approval cannot be switched on where the gateway has nowhere to keep it.
  const { approvalStoreMissing } = releaseFeatures;
  const approvalLocked = Boolean(approvalStoreMissing) && !storedHoldsWrites;
  const requireWriteApproval =
    !approvalLocked &&
    (chosen.approval ?? (storedBundle ? storedHoldsWrites : true));
  const takesRuleAway = storedHoldsWrites && !requireWriteApproval;
  // The saved bundle can have one that is not in the list of connected apps.
  const bundleServers = [
    ...connectedServers,
    ...(storedBundle?.members || [])
      .filter((id) => !connectedServers.some((srv) => srv.id === id))
      .map((id) => ({ id, label: id })),
  ];

  const currentSignature = useMemo(
    () =>
      bundleSignature({
        slug: bundleSlug,
        connectors: selectedApps,
        mode: bundleMode,
        requireApprovalForWrite: requireWriteApproval,
      }),
    [bundleSlug, selectedApps, bundleMode, requireWriteApproval],
  );

  const isSavedCurrent =
    Boolean(savedBundle) && savedBundle.signature === currentSignature;

  const bundleApprovalPreview = useMemo(() => {
    // Without a store the calls do not wait: the notice at the switch says so.
    if (!requireWriteApproval || approvalStoreMissing) return null;
    const selectedSet = new Set(selectedApps);
    const trustedSet = new Set(
      connectedServers
        .filter((srv) => srv.trustedAnnotations)
        .map((srv) => srv.id),
    );
    const rawTools = liveToolsQuery.data;
    const toolList = Array.isArray(rawTools)
      ? rawTools
      : Array.isArray(rawTools?.tools)
        ? rawTools.tools
        : [];
    const decisions = [];
    for (const tool of toolList) {
      const sid = tool?.server_id || tool?.server || "";
      if (!sid || !selectedSet.has(sid)) continue;
      const upstreamName = tool?.upstream_name || tool?.name || "";
      const annotations = tool?.annotations || null;
      const names = [`${sid}/${upstreamName}`, `${sid}__${upstreamName}`];
      const own = ownServers?.[sid];
      // What the connector's own server holds by name waits in the bundle too.
      // There a list may name a tool without its server, or by its other name.
      const heldThere = classifyToolApproval({
        policy: {
          require: "listed",
          tools:
            (own?.approval?.require || "none") === "none"
              ? []
              : heldByName(own.approval),
        },
        tool: {
          names: [
            ...names,
            upstreamName,
            seenByAClient(own?.overrides?.[`${sid}/${upstreamName}`]?.name),
          ],
        },
      });
      const decision = heldThere.requiresApproval
        ? heldThere
        : classifyToolApproval({
            policy: { require: "write", also_tools: heldByName(storedRule) },
            tool: { names, annotations },
            serverTrusted: trustedSet.has(sid),
          });
      decisions.push({
        id: `${sid}/${upstreamName}`,
        serverId: sid,
        decision,
      });
    }
    const heldCount = decisions.filter(
      (d) => d.decision.requiresApproval,
    ).length;
    const heldUnreviewedReads = decisions.filter(
      (d) => d.decision.kind === "unreviewed-read",
    );
    const unreviewedSelected = selectedApps.filter(
      (sid) => !trustedSet.has(sid),
    );
    return {
      decisions,
      heldCount,
      totalCount: decisions.length,
      heldUnreviewedReads,
      unreviewedSelected,
    };
  }, [
    requireWriteApproval,
    approvalStoreMissing,
    storedRule,
    ownServers,
    selectedApps,
    connectedServers,
    liveToolsQuery.data,
  ]);

  const routeResult = useMemo(
    () => routeCatalogTools(query, { topK: 8, readOnlyOnly }),
    [query, readOnlyOnly],
  );

  const bundlePlan = useMemo(
    () =>
      buildVirtualMcpBundlePlan({
        bundleName: bundleName.trim() || "enterprise-agent-bundle",
        savedSlug: isSavedCurrent ? savedBundle.slug : null,
        savedEndpointPath: isSavedCurrent ? savedBundle.endpointPath : null,
        connectors: selectedApps,
        mode: bundleMode,
        requireApprovalForWrite: requireWriteApproval,
        baseUrl,
        allowDynamicConnectors: bundleServers.length > 0,
        connectorToolCounts,
      }),
    [
      bundleName,
      isSavedCurrent,
      savedBundle,
      selectedApps,
      bundleMode,
      requireWriteApproval,
      baseUrl,
      bundleServers.length,
      connectorToolCounts,
    ],
  );

  const toggleBundleApp = (appId) => {
    setSaveError(null);
    choose({
      apps: selectedApps.includes(appId)
        ? selectedApps.filter((item) => item !== appId)
        : [...selectedApps, appId],
    });
  };

  const handleSaveBundle = async () => {
    if (!bundlePlan.connectors.length || saving) return;
    setSaving(true);
    setSaveError(null);
    try {
      const response = await axios.post(VIRTUAL_BUNDLES_URL, {
        slug: bundleSlug,
        // Its address typed for its name is no new title.
        ...(storedBundle && bundleName.trim() === storedSlug
          ? {}
          : { title: bundleName.trim() || bundleSlug }),
        connectors: bundlePlan.connectors,
        mode: bundleMode === "router" ? "search" : "direct",
        // Only what somebody chose here: a saved bundle keeps its rule.
        ...((!storedBundle || chosen.approval !== undefined) && {
          require_approval_for_write: requireWriteApproval,
        }),
        // Said outright: the server refuses to drop a rule without it.
        ...(takesRuleAway && { approval_policy: { mode: "none" } }),
      });
      const result = response?.data?.result ?? response?.data ?? {};
      const persistedSlug = result.slug || bundleSlug;
      const savedRule = ruleOf({
        require_approval_for_write: requireWriteApproval,
        ...result,
      });
      queryClient.setQueryData(bundlesKey, (bundles) =>
        (bundles || [])
          .filter((bundle) => bundle.slug !== persistedSlug)
          .concat({
            slug: persistedSlug,
            members: selectedApps,
            mode: bundleMode === "router" ? "search" : "direct",
            approval: savedRule,
          }),
      );
      queryClient.invalidateQueries({ queryKey: bundlesKey });
      setDraft({});
      setSavedBundle({
        slug: persistedSlug,
        virtualServerId: result.virtual_server_id || null,
        endpointPath: result.endpoint_path || `/mcp/v/${persistedSlug}`,
        members: Array.isArray(result.members)
          ? result.members
          : bundlePlan.connectors,
        mode: result.mode || (bundleMode === "router" ? "search" : "direct"),
        requireApprovalForWrite: holdsWrites(savedRule),
        // "Enforced" is said of the rule for writes. Any other one, and what a
        // connector brought without being asked for, is named.
        rule:
          savedRule.require !== "none" &&
          (!holdsWrites(savedRule) || !requireWriteApproval)
            ? savedRule
            : null,
        closedTools: result.closed_tools || [],
        waitingTools: result.waiting_tools || [],
        ruleBrought: !sameRule(savedRule, takesRuleAway ? NO_RULE : storedRule),
        version: result.version ?? null,
        gatewaySynced: result.gateway_synced !== false,
        gatewayWarning: result.gateway_warning || null,
        signature: bundleSignature({
          slug: bundleSlug,
          connectors: selectedApps,
          mode: bundleMode,
          requireApprovalForWrite: holdsWrites(savedRule),
        }),
      });
      if (gatewayId) {
        queryClient.invalidateQueries({
          queryKey: [GATEWAY_CONFIG_QUERY_KEY, gatewayId],
        });
      }
    } catch (err) {
      const msg =
        err?.response?.data?.message ||
        err?.response?.data?.detail ||
        err?.message ||
        "Could not save Virtual MCP bundle. Ensure all selected connectors are connected.";
      setSaveError(msg);
    } finally {
      setSaving(false);
    }
  };

  const handleCopyConfig = async () => {
    if (
      !isSavedCurrent ||
      !savedBundle?.gatewaySynced ||
      virtualServersDisabled
    ) {
      return;
    }
    try {
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(bundlePlan.mcpConfigJson);
      }
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  };

  const liveCatalogCounts = useMemo(
    () =>
      Array.isArray(apps) && apps.length > 0
        ? summarizeCatalogCounts(apps)
        : null,
    [apps],
  );

  const routerSummaryCopy = useMemo(() => {
    const indexedToolCount = routeResult.toolCount.toLocaleString();
    if (liveCatalogCounts) {
      const verifiedPart =
        liveCatalogCounts.verified > 0
          ? `${liveCatalogCounts.verified.toLocaleString()} verified, `
          : "";
      return `Route across ${liveCatalogCounts.connectable.toLocaleString()} connectable connectors (${verifiedPart}${liveCatalogCounts.total.toLocaleString()} catalog-listed; ${indexedToolCount} indexed tool schemas — catalog entries are unreviewed unless marked Verified) with BM25-IDF scoring and Virtual MCP bundles.`;
    }
    const verifiedPart =
      routeResult.verifiedConnectorCount > 0
        ? `${routeResult.verifiedConnectorCount.toLocaleString()} verified, `
        : "";
    return `Route across ${routeResult.indexedConnectorCount.toLocaleString()} catalog-listed REST/GraphQL connectors (${indexedToolCount} indexed tool schemas) alongside ${routeResult.reachableMcpCount.toLocaleString()} dynamic MCP servers (${verifiedPart}${routeResult.connectorCount.toLocaleString()} reachable of ${routeResult.catalogListedConnectorCount.toLocaleString()} catalog-listed; unreviewed unless marked Verified) with BM25-IDF scoring and Virtual MCP bundles.`;
  }, [liveCatalogCounts, routeResult]);

  return (
    <GatewayDetailDrawer
      open={open}
      onClose={onClose}
      returnLabel="Back to Connectors"
      width={640}
      title="Dynamic tool router & Virtual MCP"
    >
      <Box
        data-testid="tool-router-drawer"
        sx={{ display: "flex", flexDirection: "column", gap: 2 }}
      >
        <Typography variant="body2" color="text.secondary">
          {routerSummaryCopy}
        </Typography>

        <CustomTabs
          value={tab}
          onChange={(_, next) => setTab(next)}
          aria-label="Tool router and Virtual MCP modes"
        >
          <Tab value="router" label="Search router" />
          <Tab value="virtual-mcp" label="Virtual MCP bundle builder" />
        </CustomTabs>

        {tab === "router" ? (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
            <TextField
              fullWidth
              size="small"
              label="Describe the agent task"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              inputProps={{ "aria-label": "Dynamic tool router query" }}
            />

            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
              {SAMPLE_QUERIES.map((sample) => (
                <Chip
                  key={sample}
                  size="small"
                  label={sample}
                  variant={query === sample ? "filled" : "outlined"}
                  onClick={() => setQuery(sample)}
                />
              ))}
            </Box>

            <FormControlLabel
              control={
                <Switch
                  size="small"
                  checked={readOnlyOnly}
                  onChange={(event) => setReadOnlyOnly(event.target.checked)}
                />
              }
              label="Restrict to read-only safe tools"
            />

            <Box
              data-testid="tool-router-metrics"
              sx={{
                display: "grid",
                gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
                gap: 1,
                p: 1.5,
                borderRadius: 1.5,
                bgcolor: "background.neutral",
                border: 1,
                borderColor: "divider",
              }}
            >
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Est. context saved
                </Typography>
                <Typography typography="m3" fontWeight="fontWeightMedium">
                  ~{routeResult.tokenReductionPct}%
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Routing latency
                </Typography>
                <Typography typography="m3" fontWeight="fontWeightMedium">
                  {routeResult.latencyMs} ms
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Catalog indexed
                </Typography>
                <Typography typography="m3" fontWeight="fontWeightMedium">
                  {routeResult.toolCount.toLocaleString()} tools
                </Typography>
              </Box>
            </Box>

            <Divider />

            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {routeResult.matches.length === 0 ? (
                <Alert severity="info">
                  No matching tools. Try a connector or action, such as AWS
                  Lambda, Twilio SMS or Jira issues.
                </Alert>
              ) : (
                routeResult.matches.map((match) => (
                  <Box
                    key={match.fullName}
                    data-testid={`routed-tool-${match.fullName}`}
                    sx={{
                      p: 1.25,
                      borderRadius: 1.5,
                      border: 1,
                      borderColor: "divider",
                      display: "flex",
                      flexDirection: "column",
                      gap: 0.5,
                    }}
                  >
                    <Box
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 1,
                      }}
                    >
                      <Typography typography="s1" fontWeight="fontWeightMedium">
                        {match.fullName}
                      </Typography>
                      <Box
                        sx={{ display: "flex", gap: 0.5, alignItems: "center" }}
                      >
                        <Chip
                          size="small"
                          label={
                            match.destructive
                              ? "Destructive"
                              : match.readOnly
                                ? "Read-only"
                                : "Write"
                          }
                          color={
                            match.destructive
                              ? "error"
                              : match.readOnly
                                ? "success"
                                : "warning"
                          }
                          variant="outlined"
                        />
                        <Chip
                          size="small"
                          label={`Score ${match.score}`}
                          variant="outlined"
                        />
                      </Box>
                    </Box>
                    <Typography variant="body2" color="text.secondary">
                      {match.description}
                    </Typography>
                    <Box
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        mt: 0.25,
                      }}
                    >
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ fontFamily: GATEWAY_MONO }}
                      >
                        {match.method} {match.path}
                      </Typography>
                      {onSelectApp && (
                        <Button
                          variant="outlined"
                          size="small"
                          onClick={() => onSelectApp(match.connector)}
                        >
                          Inspect connector
                        </Button>
                      )}
                    </Box>
                  </Box>
                ))
              )}
            </Box>
          </Box>
        ) : (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
            <TextField
              fullWidth
              size="small"
              label="Virtual MCP bundle name"
              value={bundleName}
              onChange={(event) => setBundleName(event.target.value)}
            />

            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
              <Typography typography="s1" fontWeight="fontWeightMedium">
                Exposure mode
              </Typography>
              <ToggleButtonGroup
                exclusive
                size="small"
                value={bundleMode}
                onChange={(_, next) => next && choose({ mode: next })}
                aria-label="Virtual MCP exposure mode"
              >
                <ToggleButton value="router">
                  Search router (3 meta-tools)
                </ToggleButton>
                <ToggleButton value="direct">
                  {bundlePlan.directToolsLabel}
                </ToggleButton>
              </ToggleButtonGroup>
            </Box>

            {!virtualServersDisabled && (
              <FormControlLabel
                control={
                  <Switch
                    size="small"
                    checked={requireWriteApproval}
                    disabled={approvalLocked}
                    onChange={(event) =>
                      choose({ approval: event.target.checked })
                    }
                  />
                }
                label="Require human approval for write and destructive tools"
              />
            )}

            {!virtualServersDisabled && approvalLocked && (
              <ApprovalStoreNotice>{NO_APPROVAL_STORE}</ApprovalStoreNotice>
            )}

            {!virtualServersDisabled &&
              storedHoldsWrites &&
              requireWriteApproval &&
              approvalStoreMissing && (
                <ApprovalStoreNotice severity="warning">
                  {`This bundle has an approval rule for ${heldCalls(storedRule)}. ${CALLS_REFUSED} An Owner or Admin can switch it off: the tools then run without approval. Or whoever runs this deployment gives the gateway a Redis of its own that saves to disk.`}
                </ApprovalStoreNotice>
              )}

            {!virtualServersDisabled && takesRuleAway && (
              <Alert severity="warning" data-testid="bundle-rule-goes">
                Save takes the approval rule of this bundle away. Its tools then
                run without approval, except those that the own server of a
                connector lists.
              </Alert>
            )}

            {!virtualServersDisabled &&
              storedRule.require !== "none" &&
              !storedHoldsWrites && (
                <Alert
                  severity={approvalStoreMissing ? "warning" : "info"}
                  data-testid="bundle-stored-rule"
                >
                  {`This bundle has an approval rule for ${heldCalls(storedRule)}. ${approvalStoreMissing ? `${CALLS_REFUSED} ` : ""}Save keeps it${requireWriteApproval ? ", and asks for writes too" : ""}. You can change it under MCP servers & bundles, Virtual servers.`}
                </Alert>
              )}

            {!virtualServersDisabled && bundleApprovalPreview && (
              <Alert
                severity={
                  bundleApprovalPreview.heldUnreviewedReads.length > 0
                    ? "warning"
                    : "info"
                }
                data-testid="bundle-approval-preview"
                sx={{ py: 0.5 }}
              >
                {bundleApprovalPreview.totalCount > 0 ? (
                  <Box
                    sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}
                  >
                    <Typography variant="caption">
                      {`${bundleApprovalPreview.heldCount} of ${bundleApprovalPreview.totalCount} candidate tools will wait for approval (${bundleMode} mode). Tool hints bypass approval only on servers marked Trusted annotations.`}
                    </Typography>
                    {bundleApprovalPreview.heldUnreviewedReads.length > 0 && (
                      <Typography
                        variant="caption"
                        data-testid="bundle-approval-preview-reads"
                      >
                        {`Read-only tools held on unreviewed servers: ${bundleApprovalPreview.heldUnreviewedReads
                          .map((item) => item.id)
                          .join(", ")}.`}
                      </Typography>
                    )}
                  </Box>
                ) : (
                  <Typography variant="caption">
                    {bundleApprovalPreview.unreviewedSelected.length > 0
                      ? `Unreviewed servers (${bundleApprovalPreview.unreviewedSelected.join(", ")}) hold every tool for approval — including read-only tools — until marked Trusted annotations.`
                      : "Read-only tools with readOnlyHint=true on trusted servers run without approval; write and destructive tools wait for approval."}
                  </Typography>
                )}
              </Alert>
            )}

            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
              <Typography typography="s1" fontWeight="fontWeightMedium">
                Bundle connectors ({bundlePlan.connectors.length} selected)
              </Typography>
              <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
                {bundleServers.length > 0
                  ? bundleServers.map((srv) => {
                      const active = selectedApps.includes(srv.id);
                      return (
                        <Chip
                          key={srv.id}
                          size="small"
                          label={srv.label}
                          variant={active ? "filled" : "outlined"}
                          color={active ? "primary" : "default"}
                          onClick={() => toggleBundleApp(srv.id)}
                        />
                      );
                    })
                  : QUICK_BUNDLE_APPS.filter(
                      (id) =>
                        Object.hasOwn(APP_TOOLS, id) &&
                        !UNSERVED_REST_TOOL_CONNECTORS.has(id),
                    ).map((appId) => {
                      const active = selectedApps.includes(appId);
                      return (
                        <Chip
                          key={appId}
                          size="small"
                          label={`${appId} (${APP_TOOLS[appId].length})`}
                          variant={active ? "filled" : "outlined"}
                          color={active ? "primary" : "default"}
                          onClick={() => toggleBundleApp(appId)}
                        />
                      );
                    })}
              </Box>
            </Box>

            <Box
              data-testid="virtual-mcp-metrics"
              sx={{
                display: "grid",
                gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
                gap: 1,
                p: 1.5,
                borderRadius: 1.5,
                bgcolor: "background.neutral",
                border: 1,
                borderColor: "divider",
              }}
            >
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Est. context saved
                </Typography>
                <Typography typography="m3" fontWeight="fontWeightMedium">
                  {bundlePlan.tokenSavingsKnown
                    ? `~${bundlePlan.tokenSavingsLabel}`
                    : bundlePlan.tokenSavingsLabel}
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Exposed tools
                </Typography>
                <Typography typography="m3" fontWeight="fontWeightMedium">
                  {bundlePlan.connectors.length === 0
                    ? "Select connectors"
                    : bundlePlan.hasDynamicTools && bundlePlan.totalTools === 0
                      ? bundleMode === "router"
                        ? "3 (meta-tools)"
                        : "Discovered at runtime"
                      : bundlePlan.hasDynamicTools
                        ? `${bundlePlan.exposedTools} / ${bundlePlan.totalTools}+`
                        : `${bundlePlan.exposedTools} / ${bundlePlan.totalTools}`}
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Schema budget
                </Typography>
                <Typography typography="m3" fontWeight="fontWeightMedium">
                  {bundlePlan.exposedTokens === null
                    ? "Dynamic"
                    : bundleMode === "direct" && bundlePlan.hasDynamicTools
                      ? `~${bundlePlan.exposedTokens.toLocaleString()}+ tok`
                      : `${bundlePlan.exposedTokens.toLocaleString()} tok`}
                </Typography>
              </Box>
            </Box>

            {savedBundlesQuery.isError && !virtualServersDisabled && (
              <Alert
                severity="error"
                data-testid="saved-bundles-error"
                action={
                  <Button
                    color="inherit"
                    size="small"
                    onClick={() => savedBundlesQuery.refetch()}
                  >
                    Retry
                  </Button>
                }
              >
                The saved bundles could not be loaded. Save waits for them, so
                that it does not change one of them by mistake.
              </Alert>
            )}

            {saveError && (
              <Alert severity="error" data-testid="virtual-mcp-save-error">
                {saveError}
              </Alert>
            )}

            {virtualServersDisabled ? (
              <Alert
                severity="warning"
                data-testid="virtual-mcp-preview-banner"
              >
                Preview only — Virtual MCP servers are disabled on this
                deployment, so /mcp/v/{bundlePlan.slug} is not mounted or
                enforced.
              </Alert>
            ) : isSavedCurrent ? (
              <Alert
                severity={savedBundle.gatewaySynced ? "success" : "warning"}
                data-testid="virtual-mcp-saved-banner"
              >
                {savedBundle.gatewaySynced
                  ? `Saved Virtual MCP bundle at ${savedBundle.endpointPath} (${savedBundle.members.length} connectors, mode: ${savedBundle.mode}, write approval: ${savedBundle.requireApprovalForWrite ? "enforced" : "off"}).`
                  : `Saved bundle draft at ${savedBundle.endpointPath} (${savedBundle.members.length} connectors, mode: ${savedBundle.mode}) — pending gateway sync and not yet active.`}
                {savedBundle.rule
                  ? ` ${savedBundle.ruleBrought ? "Its connectors brought an approval rule along" : "It has an approval rule"}, for ${heldCalls(savedBundle.rule)}. ${approvalStoreMissing ? CALLS_REFUSED : "These calls wait for approval."}`
                  : ""}
                {savedBundle.closedTools.length > 0
                  ? ` This save closed, for everybody or for some callers: ${toolNames(savedBundle.closedTools)}. A connector's own server or this bundle hides, denies or limits them.`
                  : ""}
                {savedBundle.waitingTools.length > 0
                  ? ` This save put on the bundle's approval list, because a connector's own server lists them: ${toolNames(savedBundle.waitingTools)}.`
                  : ""}
                {savedBundle.gatewayWarning
                  ? ` ${savedBundle.gatewayWarning}`
                  : ""}
              </Alert>
            ) : (
              <Alert severity="info" data-testid="virtual-mcp-unsaved-banner">
                {`Save this bundle to persist your chosen connectors and write-approval policy at /mcp/v/${bundlePlan.slug} before copying the MCP client config.`}
              </Alert>
            )}

            <Box
              component="pre"
              data-testid="virtual-mcp-config"
              sx={{
                m: 0,
                p: 1.5,
                borderRadius: 1.5,
                bgcolor: "background.neutral",
                border: 1,
                borderColor: "divider",
                overflowX: "auto",
                whiteSpace: "pre-wrap",
                overflowWrap: "anywhere",
                typography: "caption",
                fontFamily: GATEWAY_MONO,
              }}
            >
              {bundlePlan.mcpConfigJson}
            </Box>

            <Box sx={{ display: "flex", justifyContent: "flex-end", gap: 1 }}>
              <Button
                variant="contained"
                color="primary"
                data-testid="save-virtual-mcp-bundle"
                disabled={
                  virtualServersDisabled ||
                  saving ||
                  !savedBundlesQuery.isSuccess ||
                  bundlePlan.connectors.length === 0
                }
                onClick={handleSaveBundle}
              >
                {saving
                  ? "Saving bundle…"
                  : isSavedCurrent
                    ? "Saved to gateway"
                    : "Save Virtual MCP bundle"}
              </Button>
              <Button
                variant="outlined"
                color="primary"
                data-testid="copy-virtual-mcp-config"
                disabled={
                  virtualServersDisabled ||
                  !isSavedCurrent ||
                  !savedBundle?.gatewaySynced
                }
                onClick={handleCopyConfig}
              >
                {copied ? "Copied MCP config" : "Copy MCP client config"}
              </Button>
            </Box>
          </Box>
        )}
      </Box>
    </GatewayDetailDrawer>
  );
}

ToolRouterDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onSelectApp: PropTypes.func,
  gatewayId: PropTypes.string,
  baseUrl: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  apps: PropTypes.arrayOf(PropTypes.object),
  // The stored virtual servers of the organization by their id.
  ownServers: PropTypes.object,
  virtualServersEnabled: PropTypes.bool,
};
