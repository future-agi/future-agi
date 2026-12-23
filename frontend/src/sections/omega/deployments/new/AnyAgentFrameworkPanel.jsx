import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { DEPLOYMENT_TIER_LIMITS } from "src/sections/settings/PricingV3/constants";

/**
 * `deploys` is true only for what the engine builds: a project with
 * omega.studio.json, omega.workflow.json or omega.agent.json, and a
 * langgraph.json whose graphs are JS or TS (EE pipeline/bundle.ts and
 * pipeline/langgraph-project.ts). It refuses every other project by name.
 * LangGraph counts only once its part is released (shell/rollout.js), as in the
 * page's own description.
 */
const FRAMEWORKS = [
  {
    id: "omega",
    label: "Omega",
    runtime: "Node 22",
    badge: "OM",
    file: "omega.studio.json",
    deploys: true,
  },
  {
    id: "langgraph-js",
    label: "LangGraph (JS/TS)",
    runtime: "Node 22",
    badge: "LG",
    file: "langgraph.json",
    deploys: true,
  },
  { id: "langgraph-py", label: "LangGraph (Python)" },
  { id: "crewai", label: "CrewAI" },
  { id: "openai-agents", label: "OpenAI Agents SDK" },
  { id: "claude-agent-sdk", label: "Anthropic Agent SDK" },
  { id: "mastra", label: "Mastra" },
  { id: "pydantic-ai", label: "PydanticAI" },
  { id: "google-adk", label: "Google ADK" },
  { id: "autogen-agentchat", label: "AutoGen" },
  { id: "strands-agents", label: "Strands Agents" },
  { id: "mcp-server", label: "MCP Server" },
  { id: "custom-http", label: "Custom HTTP / Docker" },
];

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
    return Object.freeze({
      tier: limits.label,
      runMax: formatTierRunMax(limits.maxRunDurationHours),
      conc: formatTierConcurrency(limits.maxConcurrentRuns, key),
      replicas: `${limits.minReplicas}→${limits.maxReplicas}`,
    });
  }),
);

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
          ? "Mixed Python and JS/TS graphs in langgraph.json: a project with Python graphs can't be deployed yet"
          : "Need more info: paste the graph entries too (.py or .ts/.js)",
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
        "Need more info: paste the contents of langgraph.json, pyproject.toml, package.json or Dockerfile",
    };
  }
  return null;
}

/**
 * What can be deployed: the projects the engine builds today, those it does not
 * build yet, and a box that says which of the two a pasted project file is.
 */
export default function AnyAgentFrameworkPanel({
  tracingEnabled: controlledTracing,
  onToggleTracing,
  cliReleased = false,
  langgraphReleased = false,
}) {
  const [detectInput, setDetectInput] = useState("");
  const [showLimits, setShowLimits] = useState(false);
  const [internalTracing, setInternalTracing] = useState(false);
  const tracingEnabled =
    typeof controlledTracing === "boolean"
      ? controlledTracing
      : internalTracing;

  const detected = useMemo(() => detectFromInput(detectInput), [detectInput]);
  const framework = FRAMEWORKS.find((fw) => fw.id === detected?.id);
  const deploys = (fw) =>
    fw.deploys === true && (fw.id !== "langgraph-js" || langgraphReleased);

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
              What you can deploy
            </Typography>
            <Typography typography="s2" color="text.secondary">
              A project folder with its project file at the top level. Paste a
              project file to check it first.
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

        <TextField
          fullWidth
          size="small"
          placeholder="Paste langgraph.json, package.json, pyproject.toml or a Dockerfile"
          value={detectInput}
          onChange={(e) => setDetectInput(e.target.value)}
          inputProps={{
            "aria-label": "Project file to check",
            "data-testid": "any-agent-detect-input",
          }}
        />

        {detected?.needsMoreInfo && (
          <Alert severity="info" data-testid="any-agent-detect-needs-info">
            {detected.evidence}
          </Alert>
        )}
        {framework && (
          <Alert
            severity={deploys(framework) ? "success" : "warning"}
            data-testid="any-agent-detect-evidence"
          >
            {deploys(framework)
              ? `${framework.label}: you can deploy this.`
              : `${framework.label} can't be deployed here yet.`}{" "}
            Found: {detected.evidence}.
          </Alert>
        )}
      </Box>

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
            display: "grid",
            gridTemplateColumns: {
              xs: "minmax(0, 1fr)",
              sm: "repeat(2, minmax(0, 1fr))",
            },
            gap: 1,
          }}
        >
          {FRAMEWORKS.filter(deploys).map((fw) => (
            <Box
              key={fw.id}
              data-testid={`framework-tile-${fw.id}`}
              sx={{
                p: 1.25,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                bgcolor: "background.default",
                display: "flex",
                alignItems: "center",
                gap: 1,
                minWidth: 0,
              }}
            >
              <Box
                component="span"
                aria-hidden="true"
                sx={{
                  width: 24,
                  height: 24,
                  flexShrink: 0,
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
              <Box sx={{ minWidth: 0 }}>
                <Typography typography="s2" fontWeight={600} noWrap>
                  {fw.label}
                </Typography>
                <Typography typography="s3" color="text.secondary" noWrap>
                  {fw.runtime} · {fw.file}
                </Typography>
              </Box>
            </Box>
          ))}
        </Box>
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="frameworks-not-yet"
        >
          Not yet:{" "}
          {FRAMEWORKS.filter((fw) => !deploys(fw))
            .map((fw) => fw.label)
            .join(", ")}
          .
        </Typography>
      </Box>

      <Box sx={{ p: 2 }}>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <FormControlLabel
            control={
              <Checkbox
                size="small"
                checked={tracingEnabled}
                onChange={(e) => handleTracingChange(e.target.checked)}
                inputProps={{ "data-testid": "preflight-tracing-checkbox" }}
              />
            }
            label="Send a trace of every run to Observe"
          />
          <Button
            size="small"
            variant="text"
            color="inherit"
            onClick={() => setShowLimits((v) => !v)}
            data-testid="toggle-tier-limits"
          >
            {showLimits ? "Hide plan limits" : "View plan limits"}
          </Button>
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
                gridTemplateColumns: "repeat(4, minmax(0, 1fr))",
                minWidth: 380,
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
            </Box>
            {TIER_ROWS.map((row, idx) => (
              <Box
                key={row.tier}
                sx={{
                  display: "grid",
                  gridTemplateColumns: "repeat(4, minmax(0, 1fr))",
                  minWidth: 380,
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
              </Box>
            ))}
          </Box>
        )}
      </Box>
    </Box>
  );
}

AnyAgentFrameworkPanel.propTypes = {
  tracingEnabled: PropTypes.bool,
  onToggleTracing: PropTypes.func,
  cliReleased: PropTypes.bool,
  /** LangGraph.js projects deploy here (OMEGA_PART.DEPLOY_LANGGRAPH_JS). */
  langgraphReleased: PropTypes.bool,
};
