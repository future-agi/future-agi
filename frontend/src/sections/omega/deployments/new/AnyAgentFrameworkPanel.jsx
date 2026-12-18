import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { DEPLOYMENT_TIER_LIMITS } from "src/sections/settings/PricingV3/constants";

const FRAMEWORKS = [
  { id: "omega", label: "Omega", runtime: "Node 22", badge: "OM", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: true },
  { id: "langgraph-py", label: "LangGraph (Python)", runtime: "Python 3.12", badge: "LG", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: false },
  { id: "langgraph-js", label: "LangGraph (JS/TS)", runtime: "Node 22", badge: "LG", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: true },
  { id: "crewai", label: "CrewAI", runtime: "Python 3.12", badge: "CR", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: true },
  { id: "openai-agents", label: "OpenAI Agents SDK", runtime: "Python / TS", badge: "OA", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: false },
  { id: "claude-agent-sdk", label: "Anthropic Agent SDK", runtime: "Python / TS", badge: "AN", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: false },
  { id: "mastra", label: "Mastra", runtime: "Node 22", badge: "MS", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: true },
  { id: "pydantic-ai", label: "PydanticAI", runtime: "Python 3.12", badge: "PA", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: false },
  { id: "google-adk", label: "Google ADK", runtime: "Python 3.12", badge: "AD", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: false },
  { id: "autogen-agentchat", label: "AutoGen", runtime: "Python 3.12", badge: "AG", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: false },
  { id: "strands-agents", label: "Strands Agents", runtime: "Python 3.12", badge: "ST", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: false },
  { id: "mcp-server", label: "MCP Server", runtime: "Node / Python", badge: "MC", protocols: ["/mcp", "/health"], verified: true },
  { id: "custom-http", label: "Custom HTTP / Docker", runtime: "OCI Container", badge: "DK", protocols: ["/studio/v1", "/mcp", "/a2a"], verified: true },
];

const TIER_INFRA_ROWS = Object.freeze({
  developer: Object.freeze({ pg: "1 GiB", redis: "256 MiB", ha: "Single AZ" }),
  team: Object.freeze({ pg: "25 GiB", redis: "2 GiB", ha: "Single AZ" }),
  business: Object.freeze({ pg: "250 GiB", redis: "8 GiB", ha: "HA Postgres" }),
  enterprise: Object.freeze({ pg: "Custom", redis: "Custom", ha: "Multi-AZ + VPC" }),
});

const TIER_ORDER = ["developer", "team", "business", "enterprise"];

function formatTierRunMax(hours) {
  return hours === "unlimited" ? "Unlimited" : `${hours} hr`;
}

function formatTierConcurrency(count, tierKey) {
  const formatted = Number(count).toLocaleString("en-US");
  return tierKey === "enterprise" ? `${formatted}+` : formatted;
}

export const TIER_ROWS = Object.freeze(
  TIER_ORDER.map((key) => {
    const limits = DEPLOYMENT_TIER_LIMITS[key];
    const infra = TIER_INFRA_ROWS[key];
    return Object.freeze({
      tier: limits.label,
      runMax: formatTierRunMax(limits.maxRunDurationHours),
      conc: formatTierConcurrency(limits.maxConcurrentRuns, key),
      replicas: `${limits.minReplicas}→${limits.maxReplicas}`,
      pg: infra.pg,
      redis: infra.redis,
      ha: infra.ha,
    });
  }),
);

const PLATFORM_CAPABILITIES = [
  { id: "managedMemory", label: "Managed Memory (OMEGA_MEMORY_URL)", note: "Plan / post-deploy" },
  { id: "managedPostgres", label: "Managed Postgres + PgBouncer (DATABASE_URL)", note: "Plan / post-deploy" },
  { id: "managedRedis", label: "Managed Redis / KV (REDIS_URL)", note: "Plan / post-deploy" },
  { id: "managedObjectStore", label: "Object Storage & Volumes (OMEGA_STORAGE_URL)", note: "Plan / post-deploy" },
  { id: "evalCanaryGate", label: "Eval-Gated Canary & Auto-Rollback", note: "Post-deploy" },
  { id: "aiGatewayCap", label: "AI Gateway (0% BYOK) + Budget Cap", note: "Workspace policy" },
  { id: "virtualMcp", label: "Virtual MCP + Connectors (/mcp & /a2a)", note: "Built-in" },
  { id: "warmSandboxPool", label: "Attached Warm Sandbox Pool", note: "Plan / post-deploy" },
];

export function detectFromInput(text) {
  const trimmed = String(text || "").trim();
  if (!trimmed) return null;
  const lower = trimmed.toLowerCase();
  if (lower.includes("langgraph.json") || lower.includes('"graphs"')) {
    const hasJsEntry = /\.(?:m?js|cjs|m?ts|cts)(?:["':\s,}\]]|$)/.test(lower);
    const hasPyEntry = /\.py(?:["':\s,}\]]|$)/.test(lower);
    if (hasJsEntry && !hasPyEntry) {
      return { id: "langgraph-js", evidence: "langgraph.json JS/TS graph entry" };
    }
    if (hasPyEntry && !hasJsEntry) {
      return { id: "langgraph-py", evidence: "langgraph.json Python graph entry" };
    }
    return {
      id: null,
      needsMoreInfo: true,
      evidence:
        hasPyEntry && hasJsEntry
          ? "Mixed Python and JS/TS graph entries in langgraph.json — select the target runtime below"
          : "Need more info: paste graph entries (.py or .ts/.js) or select a LangGraph runtime below",
    };
  }
  if (lower.includes("crewai")) return { id: "crewai", evidence: "crewai package dependency" };
  if (lower.includes("openai-agents")) return { id: "openai-agents", evidence: "openai-agents dependency" };
  if (lower.includes("@mastra/core")) return { id: "mastra", evidence: "@mastra/core dependency" };
  if (lower.includes("pydantic-ai")) return { id: "pydantic-ai", evidence: "pydantic-ai dependency" };
  if (lower.includes("google-adk")) return { id: "google-adk", evidence: "google-adk dependency" };
  if (lower.includes("autogen")) return { id: "autogen-agentchat", evidence: "autogen-agentchat dependency" };
  if (lower.includes("@modelcontextprotocol/sdk") || lower.includes("fastmcp")) {
    return { id: "mcp-server", evidence: "MCP server SDK detected" };
  }
  if (lower.includes("from ") && lower.includes("dockerfile")) {
    return { id: "custom-http", evidence: "Dockerfile container build" };
  }
  if (lower.includes("omega.studio.json")) return { id: "omega", evidence: "omega.studio.json manifest" };
  if (/^https?:\/\/(?:www\.)?github\.com\/[^/\s]+\/[^/\s#?]+/i.test(trimmed)) {
    return {
      id: null,
      needsMoreInfo: true,
      evidence:
        "Need more info: paste manifest contents (langgraph.json, pyproject.toml, package.json, or Dockerfile) or select a framework below",
    };
  }
  return null;
}

/**
 * Universal "Deploy ANY AI Agent" Preflight Panel:
 * - Zero-config repo/manifest auto-detection with evidence banner
 * - Equal-weight monochrome framework grid
 * - Full-stack stateful production add-ons (Managed Memory, Postgres/PgBouncer, Redis, Object Storage,
 *   traceAI OTLP, Eval-Gated Canary, AI Gateway 0% BYOK cap, Virtual MCP, Warm Sandbox Pool)
 * - Concrete Production Tier Limits comparison table
 */
export default function AnyAgentFrameworkPanel({
  selectedFramework: controlledFramework,
  onSelectFramework,
  tracingEnabled: controlledTracing,
  onToggleTracing,
  cliReleased = false,
}) {
  const [internalFramework, setInternalFramework] = useState("omega");
  const selectedFramework = controlledFramework || internalFramework;
  const [detectInput, setDetectInput] = useState("");
  const [showLimits, setShowLimits] = useState(false);
  const [internalTracing, setInternalTracing] = useState(false);
  const tracingEnabled =
    typeof controlledTracing === "boolean" ? controlledTracing : internalTracing;

  const detected = useMemo(() => detectFromInput(detectInput), [detectInput]);
  const activeFrameworkId = detected?.id || selectedFramework;
  const activeFramework =
    FRAMEWORKS.find((fw) => fw.id === activeFrameworkId) || FRAMEWORKS[0];

  const handleChoose = (id) => {
    setInternalFramework(id);
    if (onSelectFramework) onSelectFramework(id);
  };

  const handleTracingChange = (checked) => {
    setInternalTracing(checked);
    if (onToggleTracing) onToggleTracing(checked);
  };

  return (
    <Box
      data-testid="any-agent-framework-panel"
      sx={{
        mb: 2.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      {/* Header + Auto-Detect Bar */}
      <Box
        sx={{
          p: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
          display: "flex",
          flexDirection: "column",
          gap: 1.25,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Box>
            <Typography typography="h5" fontWeight={600}>
              Deploy any AI agent
            </Typography>
            <Typography typography="s2" color="text.secondary">
              Zero-config auto-detection for the frameworks below with durable threads, Managed Memory, Postgres/Redis, traceAI, and Eval-Gated Canaries.
            </Typography>
          </Box>
          {cliReleased && (
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ fontFamily: "monospace" }}
            >
              omega deploy --project .
            </Typography>
          )}
        </Box>

        <Box>
          <TextField
            fullWidth
            size="small"
            placeholder="Paste GitHub URL, langgraph.json, pyproject.toml, package.json, or Dockerfile to auto-detect..."
            value={detectInput}
            onChange={(e) => setDetectInput(e.target.value)}
            inputProps={{ "data-testid": "any-agent-detect-input" }}
          />
        </Box>

        {detected?.needsMoreInfo && (
          <Box
            data-testid="any-agent-detect-needs-info"
            sx={{
              px: 1.5,
              py: 0.75,
              border: "1px solid",
              borderColor: "warning.main",
              borderRadius: 1,
              bgcolor: "background.default",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 1,
            }}
          >
            <Typography typography="s2" fontWeight={600} color="warning.main">
              Need more info to auto-detect runtime
            </Typography>
            <Typography typography="s3" color="text.secondary">
              {detected.evidence}
            </Typography>
          </Box>
        )}

        {detected?.id && (
          <Box
            data-testid="any-agent-detect-evidence"
            sx={{
              px: 1.5,
              py: 0.75,
              border: "1px solid",
              borderColor: "success.main",
              borderRadius: 1,
              bgcolor: "background.default",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 1,
            }}
          >
            <Typography typography="s2" fontWeight={600} color="success.main">
              Auto-detected: {activeFramework.label} ({activeFramework.runtime})
            </Typography>
            <Typography typography="s3" color="text.secondary">
              Evidence: {detected.evidence} · Surfaces: {activeFramework.protocols.join(", ")}
            </Typography>
          </Box>
        )}
      </Box>

      {/* Equal-weight monochrome framework grid */}
      <Box sx={{ p: 2, borderBottom: "1px solid", borderColor: "divider" }}>
        <Typography typography="s2" fontWeight={600} sx={{ mb: 1.25 }}>
          Supported runtimes & frameworks ({FRAMEWORKS.length})
        </Typography>
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "repeat(2, minmax(0, 1fr))",
              sm: "repeat(3, minmax(0, 1fr))",
              md: "repeat(4, minmax(0, 1fr))",
            },
            gap: 1,
          }}
        >
          {FRAMEWORKS.map((fw) => {
            const isSelected = fw.id === activeFrameworkId;
            return (
              <Box
                key={fw.id}
                role="button"
                tabIndex={0}
                onClick={() => handleChoose(fw.id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    handleChoose(fw.id);
                  }
                }}
                data-testid={`framework-tile-${fw.id}`}
                sx={{
                  p: 1.25,
                  cursor: "pointer",
                  border: "1px solid",
                  borderColor: isSelected ? "text.primary" : "divider",
                  borderRadius: 1,
                  bgcolor: isSelected ? "action.selected" : "background.default",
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
                    gap: 0.75,
                  }}
                >
                  <Box
                    component="span"
                    sx={{
                      width: 24,
                      height: 24,
                      borderRadius: 0.75,
                      border: "1px solid",
                      borderColor: "divider",
                      display: "inline-flex",
                      alignItems: "center",
                      justifyContent: "center",
                      fontFamily: "monospace",
                      fontSize: 10,
                      fontWeight: 600,
                      color: "text.primary",
                      bgcolor: "background.paper",
                    }}
                  >
                    {fw.badge}
                  </Box>
                  <Typography typography="s3" color="text.secondary" noWrap>
                    {fw.runtime}
                  </Typography>
                </Box>
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 0.5,
                  }}
                >
                  <Typography typography="s2" fontWeight={isSelected ? 600 : 500} noWrap>
                    {fw.label}
                  </Typography>
                  {!fw.verified && (
                    <Chip
                      size="small"
                      variant="outlined"
                      label="Preview"
                      data-testid={`framework-preview-badge-${fw.id}`}
                      sx={{ flexShrink: 0 }}
                    />
                  )}
                </Box>
                <Typography
                  typography="s3"
                  color="text.secondary"
                  sx={{ fontFamily: "monospace" }}
                  noWrap
                >
                  {fw.protocols.join(" · ")}
                </Typography>
              </Box>
            );
          })}
        </Box>
      </Box>

      {/* Deployment Draft Option + Informational Platform Capabilities */}
      <Box sx={{ p: 2 }}>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
            mb: 1,
          }}
        >
          <Box>
            <Typography typography="s2" fontWeight={600}>
              Observability &amp; platform capabilities
            </Typography>
            <Typography typography="s3" color="text.secondary">
              Tracing syncs directly with Settings and Review. Managed add-ons below are informational and configured by workspace plan or post-deploy.
            </Typography>
          </Box>
          <Button
            size="small"
            variant="text"
            color="inherit"
            onClick={() => setShowLimits((v) => !v)}
            data-testid="toggle-tier-limits"
          >
            {showLimits ? "Hide tier limits" : "View production tier limits"}
          </Button>
        </Box>

        <Box sx={{ mb: 1.25 }}>
          <FormControlLabel
            control={
              <Checkbox
                size="small"
                checked={tracingEnabled}
                onChange={(e) => handleTracingChange(e.target.checked)}
                inputProps={{ "data-testid": "preflight-tracing-checkbox" }}
              />
            }
            label="Automatic traceAI OTLP Tracing (configure project & sampling in Settings)"
          />
        </Box>

        <Box
          data-testid="preflight-capabilities-info"
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", sm: "repeat(2, minmax(0, 1fr))" },
            gap: 0.75,
          }}
        >
          {PLATFORM_CAPABILITIES.map((cap) => (
            <Box
              key={cap.id}
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
                px: 1,
                py: 0.5,
                borderRadius: 0.75,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.default",
              }}
            >
              <Typography typography="s3" color="text.secondary" noWrap>
                {cap.label}
              </Typography>
              <Chip
                size="small"
                variant="outlined"
                label={cap.note}
                sx={{ flexShrink: 0 }}
              />
            </Box>
          ))}
        </Box>

        {showLimits && (
          <Box
            data-testid="production-tier-limits-table"
            sx={{
              mt: 1.5,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              overflowX: "auto",
            }}
          >
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: "1.1fr 1fr 0.9fr 1fr 0.9fr 0.9fr 1.2fr",
                minWidth: 580,
                px: 1.5,
                py: 0.75,
                bgcolor: "background.default",
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography typography="s3" fontWeight={600}>Tier</Typography>
              <Typography typography="s3" fontWeight={600}>Max run</Typography>
              <Typography typography="s3" fontWeight={600}>Concurrency</Typography>
              <Typography typography="s3" fontWeight={600}>Replicas</Typography>
              <Typography typography="s3" fontWeight={600}>Postgres</Typography>
              <Typography typography="s3" fontWeight={600}>Redis</Typography>
              <Typography typography="s3" fontWeight={600}>Availability</Typography>
            </Box>
            {TIER_ROWS.map((row, idx) => (
              <Box
                key={row.tier}
                sx={{
                  display: "grid",
                  gridTemplateColumns: "1.1fr 1fr 0.9fr 1fr 0.9fr 0.9fr 1.2fr",
                  minWidth: 580,
                  px: 1.5,
                  py: 0.75,
                  borderBottom: idx < TIER_ROWS.length - 1 ? "1px solid" : "none",
                  borderColor: "divider",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                <Typography typography="s3" fontWeight={600}>{row.tier}</Typography>
                <Typography typography="s3">{row.runMax}</Typography>
                <Typography typography="s3">{row.conc}</Typography>
                <Typography typography="s3">{row.replicas}</Typography>
                <Typography typography="s3">{row.pg}</Typography>
                <Typography typography="s3">{row.redis}</Typography>
                <Typography typography="s3" color="text.secondary">{row.ha}</Typography>
              </Box>
            ))}
          </Box>
        )}
      </Box>
    </Box>
  );
}

AnyAgentFrameworkPanel.propTypes = {
  selectedFramework: PropTypes.string,
  onSelectFramework: PropTypes.func,
  tracingEnabled: PropTypes.bool,
  onToggleTracing: PropTypes.func,
  cliReleased: PropTypes.bool,
};
