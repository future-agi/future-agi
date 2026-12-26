import {
  Box,
  Button,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  formatPreflightElapsed,
  hasBlockingPreflightCheck,
} from "src/api/simulate-environments/preflightChecks";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { connectorLabel } from "src/sections/agent-playground/connect/frameworkLabels";
import { fixFields } from "../../../panels/preflightChecks";
import PreflightFixLink from "../../../panels/PreflightFixLink";
import { BTN_SX, ROW_BOX_SX, T12 } from "../../drawerStyles";
import { MONO } from "./mono";
import type { PreflightBuild } from "./panelBuild.types";
import {
  type PreflightCheckRow,
  candidatesOf,
  checksOf,
} from "./preflightRows";

const IDLE_TEXT =
  "Preflight checks the source and credentials before building.";

const SUPPORTED_AGENTS_LINES = [
  "Languages: Python (3.11–3.14) and Node.js.",
  "Frameworks: LangGraph, Google ADK, CrewAI, LiveKit, Retell, Vapi, MCP, or HTTP chat.",
  "Requires a dependency manifest (pyproject.toml, requirements.txt, or package.json) and no committed secrets.",
];

function SupportedAgentsHelper() {
  return (
    <Box
      data-testid="supported-agents-helper"
      sx={{
        px: 1.5,
        py: 1,
        borderTop: "1px solid",
        borderColor: "divider",
        bgcolor: "action.hover",
      }}
    >
      <Typography sx={{ ...T12, fontWeight: 600, color: "text.primary" }}>
        Supported agents
      </Typography>
      {SUPPORTED_AGENTS_LINES.map((line) => (
        <Typography key={line} sx={{ ...T12, color: "text.secondary" }}>
          {line}
        </Typography>
      ))}
    </Box>
  );
}

const toneOf = (ok?: boolean, warn?: boolean) =>
  ok ? "status.success.fg" : warn ? "status.warning.fg" : "status.danger.fg";

const rowToneOf = (check: PreflightCheckRow) => {
  if (check.status === "skipped") return "text.secondary";
  if (check.status === "warn") return "status.warning.fg";
  return toneOf(check.ok, check.missing || check.unreached);
};

interface PreflightRowProps {
  build: PreflightBuild;
  canRun?: boolean;
  blockedReason?: string;
  onRun: () => void;
  onSelectSubfolder?: (folder: string) => void;
  readyTitle?: string;
  probeOutcomes?: boolean;
  connectorName?: (connector: string) => string;
}

/** The preflight row: a prompt to run it, then what it found. */
export function PreflightRow({
  build,
  canRun,
  blockedReason,
  onRun,
  onSelectSubfolder,
  readyTitle = "Ready to build",
  probeOutcomes = true,
  connectorName = connectorLabel,
}: PreflightRowProps) {
  const { status } = build;
  const settled = status !== "idle" && status !== "running";
  const running = status === "running";
  const failedToRun = status === "error";
  const checks =
    settled && !failedToRun ? checksOf(build.result, probeOutcomes) : [];
  const failed = checks.filter((c) => !c.ok).length;
  const hasBlock =
    settled && !failedToRun && hasBlockingPreflightCheck(build.result);
  const ready =
    settled && !failedToRun && Boolean(build.readyToSubmit) && !hasBlock;
  const credentials = build.result?.credentials;
  const candidates = settled && !failedToRun ? candidatesOf(build.result) : [];
  const elapsedLabel =
    settled && !failedToRun
      ? formatPreflightElapsed(build.result?.elapsed_ms)
      : null;
  const missingOnly =
    settled &&
    !failedToRun &&
    !ready &&
    !hasBlock &&
    failed > 0 &&
    checks.every((c) => c.ok || c.missing);
  const unreachedOnly =
    settled &&
    !failedToRun &&
    !ready &&
    !hasBlock &&
    failed > 0 &&
    checks.every((c) => c.ok || c.unreached);
  // Only server checks failed: name them rather than count them.
  const failedRows = checks.filter((c) => !c.ok);
  const serverOnly = failedRows.every((c) => c.serverCheck);
  const title = failedToRun
    ? "Preflight couldn't run"
    : ready
      ? readyTitle
      : missingOnly
        ? `Add ${failed} required key${failed === 1 ? "" : "s"} to continue`
        : unreachedOnly
          ? "Couldn't finish the credential check, try again"
          : failed && serverOnly
            ? `Needs attention: ${failedRows.map((c) => c.label).join(", ")}`
            : failed
              ? `Needs attention: ${failed} of ${checks.length} check${checks.length === 1 ? "" : "s"} failed`
              : "Needs attention";
  const scannedFiles = credentials?.scanned_files ?? 0;
  const summary = failedToRun
    ? errorMessage(build.error)
    : credentials
      ? `${scannedFiles} source file${scannedFiles === 1 ? "" : "s"} scanned${credentials.detected_connectors?.length ? ` · Detected: ${credentials.detected_connectors.map(connectorName).join(", ")}` : ""}`
      : null;
  return (
    <Box data-testid="preflight-row" sx={{ ...ROW_BOX_SX, overflow: "hidden" }}>
      {settled ? (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 1.5,
            py: 1,
            borderBottom: checks.length ? "1px solid" : "none",
            borderColor: "divider",
          }}
        >
          <Iconify
            icon={
              ready ? "solar:check-circle-bold" : "solar:danger-triangle-bold"
            }
            width={14}
            sx={{
              color: toneOf(ready, missingOnly || unreachedOnly),
              flexShrink: 0,
            }}
          />
          <Box flex={1} minWidth={0}>
            <Typography sx={{ ...T12, fontWeight: 600 }}>
              <PreflightFixLink fields={ready ? [] : fixFields(build.result)}>
                {title}
              </PreflightFixLink>
            </Typography>
            {summary && (
              <Typography sx={{ ...T12, color: "text.secondary" }}>
                {summary}
              </Typography>
            )}
          </Box>
          <Button
            variant="outlined"
            size="small"
            onClick={onRun}
            startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
            sx={{ ...BTN_SX, color: "text.secondary", flexShrink: 0 }}
          >
            Re-run
          </Button>
        </Stack>
      ) : (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{ px: 1.5, py: 1.125 }}
        >
          {running ? (
            <CircularProgress
              size={14}
              thickness={5}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
          ) : (
            <Iconify
              icon="solar:shield-check-linear"
              width={14}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
          )}
          <Typography
            sx={{
              ...T12,
              flex: 1,
              color: running ? "text.primary" : "text.secondary",
            }}
          >
            {running
              ? "Checking the source and credentials…"
              : (!canRun && blockedReason) || IDLE_TEXT}
          </Typography>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!canRun || running}
            onClick={onRun}
            sx={{ ...BTN_SX, flexShrink: 0 }}
          >
            Run preflight
          </Button>
        </Stack>
      )}
      {checks.map((c, i) => (
        <Stack
          key={c.key}
          direction="row"
          spacing={1.5}
          alignItems="flex-start"
          data-preflight-status={c.status}
          sx={{
            px: 1.5,
            py: 0.875,
            borderTop: i ? "1px solid" : "none",
            borderColor: "divider",
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography
              sx={{ ...T12, fontWeight: 600, overflowWrap: "anywhere" }}
            >
              <PreflightFixLink fields={c.fields}>{c.label}</PreflightFixLink>
            </Typography>
            {c.detail && (
              <Typography
                sx={{
                  ...T12,
                  color: "text.secondary",
                  overflowWrap: "anywhere",
                }}
              >
                {c.detail}
              </Typography>
            )}
            {c.fix && (
              <Typography sx={{ ...T12, overflowWrap: "anywhere" }}>
                {c.fix}
              </Typography>
            )}
            {c.evidence?.length > 0 && (
              <Stack direction="row" flexWrap="wrap" gap={0.5} sx={{ mt: 0.5 }}>
                {c.evidence.map((loc) => (
                  <Typography
                    key={loc}
                    component="code"
                    sx={{
                      ...T12,
                      fontFamily: MONO,
                      color: "text.primary",
                      bgcolor: "action.hover",
                      px: 0.625,
                      py: 0.125,
                      borderRadius: "4px",
                      overflowWrap: "anywhere",
                    }}
                  >
                    {loc}
                  </Typography>
                ))}
              </Stack>
            )}
          </Box>
          <Typography
            sx={{
              ...T12,
              fontWeight: 600,
              pt: 0.25,
              flexShrink: 0,
              color: rowToneOf(c),
            }}
          >
            {c.word || (c.ok ? "Verified" : "Failed")}
          </Typography>
        </Stack>
      ))}
      {candidates.length > 0 && (
        <Box
          data-testid="preflight-subfolder-candidates"
          sx={{
            px: 1.5,
            py: 0.875,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{ ...T12, fontWeight: 600, color: "text.secondary", mb: 0.5 }}
          >
            Pick an agent folder
          </Typography>
          <Stack direction="row" flexWrap="wrap" gap={0.75}>
            {candidates.map((candidate) =>
              onSelectSubfolder ? (
                <Button
                  key={candidate}
                  size="small"
                  variant="outlined"
                  onClick={() => onSelectSubfolder(candidate)}
                  sx={{
                    ...BTN_SX,
                    fontFamily: MONO,
                    color: "text.primary",
                    borderColor: "divider",
                  }}
                >
                  {candidate}
                </Button>
              ) : (
                <Typography
                  key={candidate}
                  component="code"
                  sx={{
                    ...T12,
                    fontFamily: MONO,
                    color: "text.primary",
                    bgcolor: "action.hover",
                    px: 0.75,
                    py: 0.25,
                    borderRadius: "4px",
                  }}
                >
                  {candidate}
                </Typography>
              ),
            )}
          </Stack>
        </Box>
      )}
      {elapsedLabel && (
        <Box
          data-testid="preflight-elapsed"
          sx={{
            px: 1.5,
            py: 0.625,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{
              ...T12,
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {elapsedLabel}
          </Typography>
        </Box>
      )}
      {settled && !failedToRun && !ready && <SupportedAgentsHelper />}
    </Box>
  );
}
