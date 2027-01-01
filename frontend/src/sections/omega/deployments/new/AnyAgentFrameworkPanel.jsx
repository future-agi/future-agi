import React, { useId, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { DEPLOYMENT_TIER_LIMITS } from "src/sections/settings/PricingV3/constants";

import { buildStepsOf } from "../lib/bundle";
import { TRACES_NOT_SENT } from "../lib/observeState";
import {
  pythonIsMissing,
  startCommandOf,
  startsWithPython,
} from "../lib/pythonAgent";

/**
 * What the engine builds: a project with omega.studio.json, omega.workflow.json
 * or omega.agent.json, and a langgraph.json whose graphs are JS or TS (EE
 * pipeline/bundle.ts and pipeline/langgraph-project.ts). It refuses every other
 * project, so the page offers no other. LangGraph shows only once its part is
 * released (shell/rollout.js), as in the page's own description.
 */
const PROJECTS = [
  {
    id: "omega",
    label: "Omega",
    article: "an",
    runtime: "Node 22",
    badge: "OM",
    file: "omega.studio.json",
  },
  {
    id: "langgraph-js",
    label: "LangGraph (JS/TS)",
    article: "a",
    runtime: "Node 22",
    badge: "LG",
    file: "langgraph.json",
  },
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

const parsed = (text) => {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
};

const isStudioProject = (text) =>
  /omega\.(?:studio|workflow|agent)\.json/.test(text) ||
  parsed(text)?.entries?.[0]?.id !== undefined ||
  startCommandOf(parsed(text)).length > 0;

const isDockerfile = (text) =>
  /^(?:(?:#|ARG\s)[^\n]*\n\s*)*FROM\s+\S/i.test(text);

/**
 * What a pasted text says about the project, or null for no text. Only a
 * project file settles it: a package that a project depends on does not.
 */
export function detectFromInput(text) {
  const trimmed = String(text || "").trim();
  if (!trimmed) return null;
  const lower = trimmed.toLowerCase();
  if (lower.includes("langgraph.json") || lower.includes('"graphs"')) {
    const hasJsEntry = /\.(?:m?js|cjs|m?ts|cts)(?:["':\s,}\]]|$)/.test(lower);
    const hasPyEntry = /\.py(?:["':\s,}\]]|$)/.test(lower);
    if (hasJsEntry && !hasPyEntry) {
      return {
        id: "langgraph-js",
        evidence: "langgraph.json JS/TS graph entry",
      };
    }
    if (hasPyEntry && !hasJsEntry) {
      return {
        id: "langgraph-py",
        evidence: "langgraph.json Python graph entry",
      };
    }
    return {
      id: null,
      needsMoreInfo: true,
      evidence:
        hasPyEntry && hasJsEntry
          ? "Mixed Python and JS/TS graphs in langgraph.json: only JavaScript and TypeScript graphs are built."
          : "Need more info: paste the graph entries too (.py or .ts/.js).",
    };
  }
  if (isStudioProject(trimmed)) {
    const project = parsed(trimmed);
    return {
      id: "omega",
      evidence: "omega.studio.json manifest",
      // Of the project's other files nothing is known here.
      ...(startsWithPython(project, () => undefined)
        ? {
            python: true,
            buildSteps: buildStepsOf(() => new TextEncoder().encode(trimmed)),
          }
        : {}),
    };
  }
  if (/^https?:\/\/(?:www\.)?github\.com\/[^/\s]+\/[^/\s#?]+/i.test(trimmed))
    return {
      id: null,
      needsMoreInfo: true,
      evidence: "Need more info: paste the contents of the project file.",
    };
  return {
    id: null,
    evidence: isDockerfile(trimmed) ? "A Dockerfile is not used here." : null,
  };
}

/** The answer to a pasted text, as plain facts: { severity, text }. */
function answerTo(detected, offered, langgraphReleased, server) {
  if (pythonIsMissing(detected, server))
    return {
      severity: "warning",
      text: "This project's agent is started with Python, and agents on this server have only Node.js. A deploy of it will be refused, unless the project brings its own Python, for example in .venv.",
    };
  const project = offered.find(({ id }) => id === detected.id);
  if (project)
    return {
      severity: "success",
      text: `This is ${project.article} ${project.label} project file. To deploy the project, choose its folder or a .tar.gz of it.`,
    };
  if (detected.id === "langgraph-py")
    return {
      severity: "warning",
      text: langgraphReleased
        ? "LangGraph (Python): this server builds JavaScript and TypeScript graphs only."
        : "This server builds Omega projects only.",
    };
  if (detected.needsMoreInfo)
    return { severity: "info", text: detected.evidence };
  const files = langgraphReleased
    ? "omega.studio.json, omega.workflow.json, omega.agent.json or langgraph.json"
    : "omega.studio.json, omega.workflow.json or omega.agent.json";
  const needed = `A project deploys when it has ${files} at its top level.`;
  const first = detected.id === null ? detected.evidence : null;
  return { severity: "info", text: first ? `${first} ${needed}` : needed };
}

/** What can be deployed, and a box that checks a pasted project file. */
export default function AnyAgentFrameworkPanel({
  tracingEnabled: controlledTracing,
  onToggleTracing,
  tracesSent,
  tracingSavedOn = false,
  installsPackages,
  hasPython,
  cliReleased = false,
  langgraphReleased = false,
}) {
  const notSentId = useId();
  const [detectInput, setDetectInput] = useState("");
  const [showLimits, setShowLimits] = useState(false);
  const [internalTracing, setInternalTracing] = useState(false);
  const tracingEnabled =
    typeof controlledTracing === "boolean"
      ? controlledTracing
      : internalTracing;

  const detected = useMemo(() => detectFromInput(detectInput), [detectInput]);
  const offered = PROJECTS.filter(
    ({ id }) => id !== "langgraph-js" || langgraphReleased,
  );
  const answer =
    detected &&
    answerTo(detected, offered, langgraphReleased, {
      hasPython,
      installsPackages,
    });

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
            {installsPackages === false && (
              <Typography
                typography="s2"
                color="text.secondary"
                data-testid="no-packages-note"
              >
                This server adds no packages to a project: one whose
                package.json names some that it needs cannot be deployed here.
              </Typography>
            )}
            {hasPython === false && (
              <Typography
                typography="s2"
                color="text.secondary"
                data-testid="no-python-note"
              >
                Agents here run on Node.js: a project whose agent is started
                with Python cannot be deployed here, unless it brings its own
                Python.
              </Typography>
            )}
          </Box>
          {cliReleased && (
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ fontFamily: "monospace" }}
            >
              omega deploy --platform
            </Typography>
          )}
        </Box>

        <TextField
          fullWidth
          multiline
          maxRows={6}
          size="small"
          placeholder={`Paste ${offered.map(({ file }) => file).join(" or ")}`}
          value={detectInput}
          onChange={(e) => setDetectInput(e.target.value)}
          inputProps={{
            "aria-label": "Project file to check",
            "data-testid": "any-agent-detect-input",
          }}
        />

        {answer && (
          <Alert
            severity={answer.severity}
            data-testid={
              answer.severity === "info"
                ? "any-agent-detect-needs-info"
                : "any-agent-detect-evidence"
            }
          >
            {answer.text}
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
          {offered.map((fw) => (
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
                disabled={
                  tracesSent === false && !tracingEnabled && !tracingSavedOn
                }
                onChange={(e) => handleTracingChange(e.target.checked)}
                inputProps={{
                  "data-testid": "preflight-tracing-checkbox",
                  "aria-describedby":
                    tracesSent === false ? notSentId : undefined,
                }}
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
        {tracesSent === false && (
          <Typography
            id={notSentId}
            typography="s2"
            color="text.secondary"
            data-testid="preflight-tracing-not-sent"
          >
            {TRACES_NOT_SENT}
          </Typography>
        )}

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
              <Typography typography="s3" fontWeight={600}>
                Tier
              </Typography>
              <Typography typography="s3" fontWeight={600}>
                Max run
              </Typography>
              <Typography typography="s3" fontWeight={600}>
                Concurrency
              </Typography>
              <Typography typography="s3" fontWeight={600}>
                Replicas
              </Typography>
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
                  borderBottom:
                    idx < TIER_ROWS.length - 1 ? "1px solid" : "none",
                  borderColor: "divider",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                <Typography typography="s3" fontWeight={600}>
                  {row.tier}
                </Typography>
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
  /** Whether traces can reach Observe (lib/observeState.js). */
  tracesSent: PropTypes.bool,
  /** The deployment this is a new version of has tracing on. */
  tracingSavedOn: PropTypes.bool,
  /** Whether the server installs packages; undefined when it does not say. */
  installsPackages: PropTypes.bool,
  hasPython: PropTypes.bool,
  cliReleased: PropTypes.bool,
  /** LangGraph.js projects deploy here (OMEGA_PART.DEPLOY_LANGGRAPH_JS). */
  langgraphReleased: PropTypes.bool,
};
