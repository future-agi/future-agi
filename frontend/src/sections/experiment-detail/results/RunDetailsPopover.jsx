import React, { useCallback, useRef } from "react";
import { causesText } from "src/sections/common/Runs/errorCause";
import {
  ledgerNounOf,
  runLedgerLine,
  sampleLine,
  spendLine,
} from "src/sections/common/Runs/runLedger";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Divider,
  IconButton,
  Popover,
  Stack,
  Typography,
} from "@mui/material";
import { useNavigate } from "react-router-dom";
import Iconify from "src/components/iconify";
import { copyToClipboard } from "src/utils/utils";
import { enqueueSnackbar } from "src/components/snackbar";
import { fDateTime, fToNowStrict } from "src/utils/format-time";
import RunChip from "src/sections/common/Runs/RunChip";
import { VersionNumber } from "src/sections/common/Datasets/VersionChip";
import SplitChips from "src/sections/common/Datasets/SplitChips";
import DirectionIcon from "src/sections/common/Metrics/DirectionIcon";
import {
  getRunStatus,
  runProgressOf,
} from "src/sections/common/Runs/runStatus";
import { canRerunHere, runKindOf } from "src/sections/common/Runs/runKind";
import { settingsText } from "src/sections/common/Runs/provenanceModel";
import ExperimentSchedule from "src/sections/common/RunSettings/Schedule/ExperimentSchedule";
import RunSourceBlock, { useRunWithConfig } from "./RunSourceBlock";
import { missingScoresOf, withEvalFailures } from "./evalFailureShare";
import { promptDoorState } from "src/sections/workbench/createPrompt/workbenchPrefill";
import { compareUrl } from "src/sections/develop-detail/ExperimentTab/leaderboardModel";
import { amendmentLines } from "./drawer/cellHistoryModel";
import { originLine } from "src/sections/common/Runs/originModel";
import { runSettingsLines } from "src/sections/common/RunSettings/runSettingsLines";
import { voiceSourceLine } from "./runSourceLines";
import {
  agentLinkOf,
  promptLinkOf,
  withRecordedTarget,
} from "src/sections/common/RunSettings/targetLinks";

const Section = ({ title, children }) => (
  <Stack spacing={0.75}>
    <Typography typography="s3" color="text.disabled">
      {title}
    </Typography>
    {children}
  </Stack>
);
Section.propTypes = { title: PropTypes.string, children: PropTypes.node };

const Line = ({ label, children }) => (
  <Stack direction="row" gap={1} alignItems="baseline" sx={{ minWidth: 0 }}>
    <Typography
      typography="s2"
      color="text.secondary"
      sx={{ width: 96, flexShrink: 0 }}
    >
      {label}
    </Typography>
    <Box
      sx={{
        minWidth: 0,
        flex: 1,
        typography: "s2",
        color: "text.primary",
        wordBreak: "break-word",
      }}
    >
      {children}
    </Box>
  </Stack>
);
Line.propTypes = { label: PropTypes.string, children: PropTypes.node };

const paramsText = (params) =>
  Object.entries(params ?? {})
    .filter(([k, v]) => v != null && !["providers", "logoUrl"].includes(k))
    .map(([k, v]) => `${k} ${v}`)
    .join(" · ");

const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

// `v3` · `pass ≥ 0.7` of one eval in one run. A pin saved without a version
// number is only an id, which says nothing here.
const evalText = (metric, runId) => {
  const version = metric.version_labels?.[runId] ?? metric.version;
  return [
    UUID.test(version) ? null : version,
    // Without a declared direction a score neither passes nor fails.
    metric.pass_threshold != null && metric.higher_is_better != null
      ? `pass ${metric.higher_is_better ? "≥" : "≤"} ${metric.pass_threshold}`
      : null,
  ]
    .filter(Boolean)
    .join(" · ");
};

// The server starts saved schedules every minute (the schedule
// dispatch-experiment-schedules). Only a run it can start itself offers one:
// it can't run the customer's own code again.
const EXPERIMENT_SCHEDULE_OFFERED = true;

// A Popover measures itself when it opens, not when its content grows later
// (the schedule form, a run's config that arrives): place it again then, so
// its end never stays below the window.
const usePlaceAgain = () => {
  const action = useRef(null);
  const watcher = useRef(null);
  const content = useCallback((node) => {
    watcher.current?.disconnect();
    watcher.current = node
      ? new ResizeObserver(() => action.current?.updatePosition())
      : null;
    watcher.current?.observe(node);
  }, []);
  return { action, content };
};

/**
 * Run details (PRODUCT-SPEC §3.10.11, 360 px, from a run chip's menu):
 * Dataset · Target · Evals · Run params · Metadata · ID.
 */
const RunDetailsPopover = ({
  anchorEl,
  onClose,
  run: shownRun,
  color,
  metrics = [],
}) => {
  const navigate = useNavigate();
  const run = withRecordedTarget(shownRun);
  const { full } = useRunWithConfig(run);
  const { action, content } = usePlaceAgain();
  if (!run) return null;
  // R2 kinds (My code, Traces, Harness) are described by Source alone.
  const r2Kind = ["code", "traces", "harness"].includes(runKindOf(full));
  const t = run.target ?? {};
  // A Voice agent run is an HTTP source with protocol "voice".
  const voiceRun =
    t.source === "voice" ||
    ((full ?? run).config?.http ?? (full ?? run).config?.endpoint)?.protocol ===
      "voice";
  const status = getRunStatus(run);
  const p = runProgressOf(run);
  const runMetrics = metrics.filter((m) => (m.runs ?? []).includes(run.run_id));
  const metadata = Object.entries(run.metadata ?? {}).filter(
    ([, v]) => v != null && v !== "",
  );

  return (
    <>
      <Popover
        action={action}
        open={!!anchorEl}
        anchorEl={anchorEl}
        onClose={onClose}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{ paper: { sx: { width: 360, mt: 0.5, borderRadius: 1 } } }}
      >
        <Stack ref={content} spacing={1.5} sx={{ p: 2 }}>
          <Stack direction="row" alignItems="center" gap={1}>
            <RunChip run={run} color={color} size="medium" />
          </Stack>
          <Typography typography="s2" color="text.secondary">
            {`${run.experiment_name ?? ""} · ${withEvalFailures(status.label, missingScoresOf([full ?? run]))}${run.created_by?.name ? ` · ${run.created_by.name}` : ""}${run.created_at ? ` · ${fToNowStrict(run.created_at)}` : ""}`}
          </Typography>
          <Divider />

          <Section title="Source">
            <RunSourceBlock run={run} />
          </Section>

          <Section title="Dataset">
            {/* A run's dataset version has no number yet, and its splits are
                not sent: each line shows only when the read says it. */}
            {run.dataset_version?.number != null && (
              <Line label="Version">
                <Stack
                  direction="row"
                  gap={0.75}
                  alignItems="center"
                  flexWrap="wrap"
                >
                  <VersionNumber number={run.dataset_version.number} />
                  {run.dataset_version.tag && (
                    <Typography typography="s2" color="text.secondary">
                      {run.dataset_version.tag}
                    </Typography>
                  )}
                  {run.dataset_version.is_latest === false && (
                    <Typography typography="s2" color="warning.dark">
                      not latest
                    </Typography>
                  )}
                </Stack>
              </Line>
            )}
            {Array.isArray(run.splits) && (
              <Line label="Splits">
                {run.splits.length ? (
                  <SplitChips splits={run.splits} max={3} />
                ) : (
                  "All rows"
                )}
              </Line>
            )}
            <Line label="Rows">{`${Number(p.total || 0).toLocaleString("en-US")} rows${run.trials > 1 ? ` × ${run.trials} tries` : ""}`}</Line>
            {run.started_at && (
              <Line label="Snapshot">{fDateTime(run.started_at)}</Line>
            )}
          </Section>

          {!r2Kind && run.target_type && (
            <Section title="Target">
              {run.target_type === "prompt" && (
                <>
                  {t.prompt_name && (
                    <Line label="Prompt">
                      {`${t.prompt_name} ${t.prompt_version_name ?? ""}`.trim()}
                    </Line>
                  )}
                  {t.model && <Line label="Model">{t.model}</Line>}
                  {paramsText(t.model_params) && (
                    <Line label="Params">{paramsText(t.model_params)}</Line>
                  )}
                  {t.prompt_id && (
                    <Button
                      size="small"
                      variant="outlined"
                      endIcon={
                        <Iconify
                          icon="solar:arrow-right-up-linear"
                          width={13}
                        />
                      }
                      onClick={() =>
                        navigate(promptLinkOf(t, { config: full?.config }), {
                          state: promptDoorState(run, full?.config),
                        })
                      }
                      sx={{ alignSelf: "flex-start", typography: "s2" }}
                    >
                      Open in Prompts
                    </Button>
                  )}
                </>
              )}
              {run.target_type === "agent" && (
                <>
                  <Line label="Agent">{`${t.graph_name ?? ""} · ${t.version_name ?? ""}`}</Line>
                  {t.graph_id ? (
                    <Button
                      size="small"
                      variant="outlined"
                      endIcon={
                        <Iconify
                          icon="solar:arrow-right-up-linear"
                          width={13}
                        />
                      }
                      onClick={() =>
                        navigate(agentLinkOf(t, { config: full?.config }))
                      }
                      sx={{ alignSelf: "flex-start", typography: "s2" }}
                    >
                      Open in Agent Playground
                    </Button>
                  ) : null}
                </>
              )}
              {run.target_type === "external" && (
                <>
                  <Line label="Source">GitHub Actions</Line>
                  <Line label="Branch">{t.branch}</Line>
                  <Line label="Commit">{t.commit}</Line>
                  {(t.pr_url || t.ci_job_url) && (
                    <Line label="CI job">{t.ci_job_url ?? t.pr_url}</Line>
                  )}
                </>
              )}
              {/* L7c g2 (result:endpoint-runs): an A2A or MCP run names its
                  agent / server and tool, never `Endpoint · POST`. */}
              {run.target_type === "http" && t.source === "a2a" && (
                <Line label="A2A agent">{`${t.url ?? ""} · skill ${t.skill ?? ""}`}</Line>
              )}
              {run.target_type === "http" && t.source === "mcp_tool" && (
                <Line label="MCP tool">{`${t.server ?? ""} · ${t.tool ?? ""}`}</Line>
              )}
              {run.target_type === "http" && voiceRun && (
                <Line label="Voice agent">
                  {voiceSourceLine(full ?? run).replace(
                    /^Voice agent( · )?/,
                    "",
                  ) || "Simulated calls"}
                </Line>
              )}
              {run.target_type === "http" && !t.source && !voiceRun && (
                <Line label="Endpoint">{`${t.method ?? "POST"} ${t.url ?? ""}`}</Line>
              )}
            </Section>
          )}

          {runMetrics.length > 0 && (
            <Section title="Evals">
              {runMetrics.map((m) => (
                <Stack
                  key={m.key}
                  direction="row"
                  alignItems="center"
                  gap={0.75}
                >
                  <Typography typography="s2">{m.name}</Typography>
                  <DirectionIcon
                    higherIsBetter={m.higher_is_better}
                    size={12}
                  />
                  <Typography typography="s3" color="text.secondary">
                    {evalText(m, run.run_id)}
                  </Typography>
                </Stack>
              ))}
            </Section>
          )}

          {run.started_from ? (
            <Section title="Started from">
              <Stack direction="row" alignItems="center" gap={1}>
                <Typography typography="s2">{`${run.label} is run ${run.attempt} of ${run.started_from.label?.split("·")[0] ?? run.started_from.label}; ${run.started_from.label} keeps its results.`}</Typography>
                <Button
                  size="small"
                  variant="outlined"
                  data-testid="compare-with-parent"
                  onClick={() => {
                    onClose();
                    navigate(
                      compareUrl(run.dataset_id, {
                        runIds: [run.started_from.run_id, run.run_id],
                        baselineId: run.started_from.run_id,
                        tab: "data",
                      }),
                    );
                  }}
                >
                  {`Compare with ${run.started_from.label}`}
                </Button>
              </Stack>
            </Section>
          ) : null}

          {run.amendments?.length ? (
            <Section title="Activity">
              {amendmentLines(run.amendments).map((line, i) => (
                <Typography
                  key={`${i}-${line}`}
                  typography="s2"
                  data-testid="run-activity"
                >
                  {line}
                </Typography>
              ))}
            </Section>
          ) : null}

          {/* A run uploaded by the customer's code was not made in the app; the
              read names a source only for an endpoint run made here. */}
          {(run.task_kind !== "external" || run.source === "http") && (
            <Section title="Origin">
              <Typography typography="s2" data-testid="run-origin">
                {originLine(run)}
              </Typography>
            </Section>
          )}

          {EXPERIMENT_SCHEDULE_OFFERED &&
          run.experiment_id &&
          canRerunHere(full ?? run) ? (
            <ExperimentSchedule experimentId={run.experiment_id} />
          ) : null}

          <Section title="Run params">
            <Line label="Tries">{run.trials ?? 1}</Line>
            <Line label="Concurrency">{run.concurrency ?? "—"}</Line>
            {settingsText(full?.config ?? {}) ? (
              <Line label="Limits">{settingsText(full.config)}</Line>
            ) : null}
            {runSettingsLines(full?.config).map(([label, text]) => (
              <Line key={label} label={label}>
                {text}
              </Line>
            ))}
            {run.sample ? (
              <Line label="Rows">
                {sampleLine(run.sample, { noun: ledgerNounOf(run.ledger) })}
              </Line>
            ) : null}
            <Line label="Progress">
              {run.ledger
                ? runLedgerLine(run)
                : `${p.done} of ${p.total} rows${p.errors ? ` · ${p.errors} errored` : ""}${run.errors_by_cause?.length ? ` (${causesText(run.errors_by_cause)})` : ""}`}
            </Line>
            {spendLine(run) ? (
              <Line label="Spend">{spendLine(run)}</Line>
            ) : null}
          </Section>

          {metadata.length > 0 && (
            <Section title="Metadata">
              {metadata.map(([k, v]) => (
                <Line key={k} label={k}>
                  {typeof v === "object" ? JSON.stringify(v) : String(v)}
                </Line>
              ))}
            </Section>
          )}

          <Divider />
          <Stack direction="row" alignItems="center" gap={0.5}>
            <Typography typography="s2" color="text.secondary">
              ID
            </Typography>
            <Typography
              typography="s2"
              noWrap
              sx={{ fontFamily: "monospace", minWidth: 0 }}
            >
              {run.run_id}
            </Typography>
            <IconButton
              size="small"
              aria-label="Copy run ID"
              onClick={() => {
                copyToClipboard(run.run_id);
                enqueueSnackbar("Run ID copied", { variant: "success" });
              }}
            >
              <Iconify icon="solar:copy-linear" width={14} />
            </IconButton>
          </Stack>
        </Stack>
      </Popover>
    </>
  );
};

RunDetailsPopover.propTypes = {
  anchorEl: PropTypes.any,
  onClose: PropTypes.func.isRequired,
  run: PropTypes.object,
  color: PropTypes.object,
  metrics: PropTypes.array,
};

export default RunDetailsPopover;
