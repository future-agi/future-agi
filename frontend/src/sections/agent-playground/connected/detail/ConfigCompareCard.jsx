import PropTypes from "prop-types";
import React, { useMemo } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useAgentRuns, useVersionDiff } from "src/api/agents/agentDetail";
import { paths } from "src/routes/paths";
import { StockDensity } from "src/theme/stock-density";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { Card, LineSkeleton, Pill } from "./bits";
import { agentDetailPath } from "./agentDetailTabs";
import { MONO } from "./format";
import { olderFirst } from "./code/diffModel";

// Matches AgentRunsQuerySerializer's max_value=20 limit cap.
const AGENT_RUNS_MAX_LIMIT = 20;

function formatValue(value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

/**
 * Find the most recent environment (at the same environment version) that has
 * completed simulation runs for both `baseId` and `headId`, returning a direct
 * Simulate Run Compare URL with the older (`baseId`) run first as baseline.
 */
export function findSameScenarioComparePair(runs, baseId, headId) {
  if (!Array.isArray(runs) || !baseId || !headId || baseId === headId) {
    return null;
  }
  const byEnvVersion = new Map();
  for (const run of runs) {
    if (run?.status !== "completed") continue;
    const envId = run?.environment?.id;
    const runId = run?.testExecutionId;
    const verId = run?.agentVersion?.id;
    if (!envId || !runId || !verId) continue;
    if (verId !== baseId && verId !== headId) continue;
    const envVerKey =
      run?.environmentVersion?.id ?? run?.environmentVersion?.number ?? "";
    const groupKey = `${envId}::${envVerKey}`;
    if (!byEnvVersion.has(groupKey)) {
      byEnvVersion.set(groupKey, {
        envId,
        envName: run.environment.name ?? "",
        baseRunId: null,
        headRunId: null,
      });
    }
    const entry = byEnvVersion.get(groupKey);
    if (verId === baseId && !entry.baseRunId) entry.baseRunId = runId;
    if (verId === headId && !entry.headRunId) entry.headRunId = runId;
    if (entry.baseRunId && entry.headRunId) {
      return {
        ...entry,
        url: paths.dashboard.simulate.environments.compare(envId, [
          entry.baseRunId,
          entry.headRunId,
        ]),
      };
    }
  }
  return null;
}

function VersionField({ label, value, versions, onChange }) {
  return (
    <TextField
      select
      size="small"
      label={label}
      value={value || ""}
      onChange={(e) => onChange(e.target.value)}
      sx={{ minWidth: 140 }}
      SelectProps={{ MenuProps: { PaperProps: { sx: { maxHeight: 320 } } } }}
    >
      {versions.map((v) => (
        <MenuItem key={v.id} value={v.id}>
          {v.label}
          {v.isActive ? " · in production" : ""}
        </MenuItem>
      ))}
    </TextField>
  );
}

VersionField.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string,
  versions: PropTypes.arrayOf(PropTypes.object).isRequired,
  onChange: PropTypes.func.isRequired,
};

export default function ConfigCompareCard({
  agentId,
  versions,
  headId,
  baseId,
  onChange,
}) {
  const navigate = useNavigate();
  const head = versions.find((v) => v.id === headId);
  const base = versions.find((v) => v.id === baseId);
  const same = Boolean(headId && headId === baseId);

  const diff = useVersionDiff(agentId, same ? null : baseId, headId);
  const runs = useAgentRuns(agentId, {
    limit: AGENT_RUNS_MAX_LIMIT,
    enabled: !same,
  });

  const comparePair = useMemo(
    () => findSameScenarioComparePair(runs.data, baseId, headId),
    [runs.data, baseId, headId],
  );

  const pick = (left, right) => {
    const [older, newer] = olderFirst(versions, left, right);
    onChange(newer, older);
  };

  const paramDiffs = diff.data?.parameter_diffs ?? [];
  const promptDiff = diff.data?.prompt_diff ?? null;
  const promptChunks = promptDiff?.chunks ?? [];
  const summaryLines = diff.data?.summary ?? [];
  const hasAnyChange =
    paramDiffs.length > 0 || Boolean(promptDiff?.has_changes);

  const handleCompareScores = () => {
    if (comparePair?.url) {
      navigate(comparePair.url);
      return;
    }
    navigate(agentDetailPath(agentId, "environments"));
  };

  return (
    <Box component="section" aria-label="Compare">
      <Card
        title="Compare"
        action={
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={same}
            onClick={handleCompareScores}
          >
            Compare scores
          </Button>
        }
      >
      <Stack spacing={1.5} sx={{ p: 1.5 }}>
        <Stack
          direction="row"
          spacing={1.25}
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
        >
          <VersionField
            label="Base"
            value={baseId}
            versions={versions}
            onChange={(next) => pick(next, headId)}
          />
          <VersionField
            label="Target"
            value={headId}
            versions={versions}
            onChange={(next) => pick(baseId, next)}
          />
          {!same && !comparePair && !runs.isLoading && (
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              Run both versions in an environment to compare scores on the same
              scenarios.
            </Typography>
          )}
        </Stack>

        {same ? (
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Pick two different versions to see what changed.
          </Typography>
        ) : diff.isLoading ? (
          <StockDensity>
            <Stack spacing={0.75}>
              <LineSkeleton width="60%" />
              <LineSkeleton width="85%" />
              <LineSkeleton width="70%" />
            </Stack>
          </StockDensity>
        ) : diff.isError ? (
          <Typography sx={{ typography: "s2", color: "status.danger.fg" }}>
            {errorMessage(diff.error)}
          </Typography>
        ) : !hasAnyChange ? (
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {`No configuration or prompt changes between ${base?.label ?? "base"} and ${head?.label ?? "target"}.`}
          </Typography>
        ) : (
          <Stack spacing={1.5}>
            {summaryLines.length > 0 && (
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {summaryLines.join(" · ")}
              </Typography>
            )}

            {paramDiffs.length > 0 && (
              <Stack spacing={0.75}>
                <Typography sx={{ typography: "s1", color: "text.primary" }}>
                  Configuration changes
                </Typography>
                <Stack
                  divider={
                    <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
                  }
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: 1,
                  }}
                >
                  {paramDiffs.map((item) => (
                    <Stack
                      key={item.key}
                      direction="row"
                      spacing={1}
                      alignItems="center"
                      flexWrap="wrap"
                      useFlexGap
                      sx={{ px: 1.25, py: 0.75 }}
                    >
                      <Typography
                        sx={{
                          typography: "s2",
                          fontFamily: MONO,
                          color: "text.primary",
                        }}
                      >
                        {item.key}
                      </Typography>
                      <Pill
                        tone={
                          item.change_type === "modified"
                            ? "primary"
                            : "neutral"
                        }
                      >
                        {item.change_type}
                      </Pill>
                      <Typography
                        sx={{
                          typography: "s3",
                          fontFamily: MONO,
                          color: "status.danger.fg",
                        }}
                      >
                        {formatValue(item.base_value)}
                      </Typography>
                      <Typography
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        →
                      </Typography>
                      <Typography
                        sx={{
                          typography: "s3",
                          fontFamily: MONO,
                          color: "status.success.fg",
                        }}
                      >
                        {formatValue(item.target_value)}
                      </Typography>
                    </Stack>
                  ))}
                </Stack>
              </Stack>
            )}

            {promptDiff?.has_changes && (
              <Stack spacing={0.75}>
                <Stack direction="row" spacing={1} alignItems="center">
                  <Typography sx={{ typography: "s1", color: "text.primary" }}>
                    Prompt changes
                  </Typography>
                  <Typography
                    sx={{ typography: "s3", color: "status.success.fg" }}
                  >
                    +{promptDiff.added_lines}
                  </Typography>
                  <Typography
                    sx={{ typography: "s3", color: "status.danger.fg" }}
                  >
                    -{promptDiff.removed_lines}
                  </Typography>
                </Stack>
                <Box
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: 1,
                    maxHeight: 320,
                    overflow: "auto",
                    fontFamily: MONO,
                    typography: "s3",
                  }}
                >
                  {promptChunks.map((chunk, idx) => {
                    const isAdded = chunk.type === "added";
                    const isRemoved = chunk.type === "removed";
                    return (
                      <Box
                        key={`${chunk.type}-${idx}-${chunk.line}`}
                        sx={{
                          px: 1.25,
                          py: 0.25,
                          whiteSpace: "pre-wrap",
                          bgcolor: isAdded
                            ? "status.success.bg"
                            : isRemoved
                              ? "status.danger.bg"
                              : "transparent",
                          color: isAdded
                            ? "status.success.fg"
                            : isRemoved
                              ? "status.danger.fg"
                              : "text.secondary",
                        }}
                      >
                        {`${isAdded ? "+" : isRemoved ? "-" : " "} ${chunk.line}`}
                      </Box>
                    );
                  })}
                </Box>
              </Stack>
            )}
          </Stack>
        )}
      </Stack>
      </Card>
    </Box>
  );
}

ConfigCompareCard.propTypes = {
  agentId: PropTypes.string.isRequired,
  versions: PropTypes.arrayOf(PropTypes.object).isRequired,
  headId: PropTypes.string,
  baseId: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};
