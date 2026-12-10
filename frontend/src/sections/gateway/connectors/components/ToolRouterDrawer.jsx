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
import Tabs from "@mui/material/Tabs";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";

import { GatewayDetailDrawer } from "../../components/frame";
import { summarizeCatalogCounts } from "../catalog-model";
import { PARITY_APP_TOOLS as APP_TOOLS } from "../parity-tools-catalog.generated";
import {
  buildVirtualMcpBundlePlan,
  routeCatalogTools,
} from "../tool-router-client";

const SAMPLE_QUERIES = [
  "Create a GitHub pull request and notify Slack",
  "Issue a Stripe refund and inspect customer invoices",
  "Run a Salesforce SOQL query for enterprise deals",
  "Upload object to AWS S3 and query Datadog logs",
  "Run Future AGI TraceAI standalone evaluation",
];

const QUICK_BUNDLE_APPS = [
  "github",
  "slack",
  "linear",
  "notion",
  "salesforce",
  "hubspot",
  "stripe",
  "snowflake",
  "aws-s3",
  "aws-lambda",
  "datadog",
  "openai",
  "anthropic",
  "future-agi-traceai",
];

export default function ToolRouterDrawer({
  open,
  onClose,
  onSelectApp,
  baseUrl,
  apps = null,
}) {
  const [tab, setTab] = useState("router");
  const [query, setQuery] = useState(SAMPLE_QUERIES[0]);
  const [readOnlyOnly, setReadOnlyOnly] = useState(false);
  const [bundleName, setBundleName] = useState("enterprise-agent-bundle");
  const [bundleMode, setBundleMode] = useState("router");
  const [requireWriteApproval, setRequireWriteApproval] = useState(true);
  const [selectedApps, setSelectedApps] = useState([
    "github",
    "slack",
    "linear",
    "stripe",
    "future-agi-traceai",
  ]);
  const [copied, setCopied] = useState(false);

  const routeResult = useMemo(
    () => routeCatalogTools(query, { topK: 8, readOnlyOnly }),
    [query, readOnlyOnly],
  );

  const bundlePlan = useMemo(
    () =>
      buildVirtualMcpBundlePlan({
        bundleName: bundleName.trim() || "enterprise-agent-bundle",
        connectors: selectedApps,
        mode: bundleMode,
        requireApprovalForWrite: requireWriteApproval,
        baseUrl,
      }),
    [bundleName, selectedApps, bundleMode, requireWriteApproval, baseUrl],
  );

  const toggleBundleApp = (appId) => {
    setSelectedApps((prev) =>
      prev.includes(appId)
        ? prev.filter((item) => item !== appId)
        : [...prev, appId],
    );
  };

  const handleCopyConfig = async () => {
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
    () => (Array.isArray(apps) && apps.length > 0 ? summarizeCatalogCounts(apps) : null),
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
      width={600}
      title="Dynamic tool router & Virtual MCP"
    >
      <Box
        data-testid="tool-router-drawer"
        sx={{ display: "flex", flexDirection: "column", gap: 2 }}
      >
        <Typography variant="body2" color="text.secondary">
          {routerSummaryCopy}
        </Typography>

        <Tabs
          value={tab}
          onChange={(_, next) => setTab(next)}
          aria-label="Tool router and Virtual MCP modes"
          sx={{ borderBottom: 1, borderColor: "divider" }}
        >
          <Tab value="router" label="Dynamic BM25-IDF router" />
          <Tab value="virtual-mcp" label="Virtual MCP bundle builder" />
        </Tabs>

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
                <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                  ~{routeResult.tokenReductionPct}%
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Routing latency
                </Typography>
                <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                  {routeResult.latencyMs} ms
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Catalog indexed
                </Typography>
                <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                  {routeResult.toolCount.toLocaleString()} tools
                </Typography>
              </Box>
            </Box>

            <Divider />

            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {routeResult.matches.length === 0 ? (
                <Alert severity="info">
                  No matching tools found for this query. Try naming an app or
                  action such as GitHub pull request, Stripe refund, or Datadog
                  logs.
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
                      <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
                        {match.fullName}
                      </Typography>
                      <Box sx={{ display: "flex", gap: 0.5, alignItems: "center" }}>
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
                        sx={{ fontFamily: "monospace" }}
                      >
                        {match.method} {match.path}
                      </Typography>
                      {onSelectApp && (
                        <Button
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
              <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
                Exposure mode
              </Typography>
              <ToggleButtonGroup
                exclusive
                size="small"
                value={bundleMode}
                onChange={(_, next) => next && setBundleMode(next)}
                aria-label="Virtual MCP exposure mode"
              >
                <ToggleButton value="router">
                  Dynamic BM25-IDF router (3 meta-tools)
                </ToggleButton>
                <ToggleButton value="direct">
                  Direct tools ({bundlePlan.totalTools} schemas)
                </ToggleButton>
              </ToggleButtonGroup>
            </Box>

            <FormControlLabel
              control={
                <Switch
                  size="small"
                  checked={requireWriteApproval}
                  onChange={(event) =>
                    setRequireWriteApproval(event.target.checked)
                  }
                />
              }
              label="Require human approval for write and destructive tools"
            />

            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
              <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
                Bundle connectors ({bundlePlan.connectors.length} selected)
              </Typography>
              <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
                {QUICK_BUNDLE_APPS.filter((id) =>
                  Object.hasOwn(APP_TOOLS, id),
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
                <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                  ~{bundlePlan.tokenSavingsPct}%
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Exposed tools
                </Typography>
                <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                  {bundlePlan.exposedTools} / {bundlePlan.totalTools}
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Schema budget
                </Typography>
                <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                  {bundlePlan.exposedTokens.toLocaleString()} tok
                </Typography>
              </Box>
            </Box>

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
                fontSize: 12,
                fontFamily: "monospace",
              }}
            >
              {bundlePlan.mcpConfigJson}
            </Box>

            <Box sx={{ display: "flex", justifyContent: "flex-end", gap: 1 }}>
              <Button
                variant="contained"
                color="primary"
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
  baseUrl: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  apps: PropTypes.arrayOf(PropTypes.object),
};
