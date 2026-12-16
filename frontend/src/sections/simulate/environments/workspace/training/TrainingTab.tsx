import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  LinearProgress,
  List,
  ListItemButton,
  ListItemText,
  Stack,
  Typography,
} from "@mui/material";
import {
  type RlUiHeldOutItem,
  type RlUiRunDetailResponse,
  type RlUiRunRow,
  useRlAttempts,
  useRlHeldOutEvaluations,
  useRlTrainingRunDetail,
  useRlTrainingRuns,
} from "src/api/simulate-environments/rlTraining";
import CompareCard from "./CompareCard";
import HeldOutPanel from "./HeldOutPanel";
import TrainingCurve from "./TrainingCurve";

export interface TrainingTabProps {
  env: {
    id?: string;
    name?: string;
  };
}

function formatPct(rate: number | null | undefined): string {
  if (rate == null || !Number.isFinite(rate)) return "—";
  return `${(rate * 100).toFixed(1)}%`;
}

function buildEvalCardJson(
  env: { id?: string; name?: string },
  runDetail: RlUiRunDetailResponse | undefined,
  evaluation: RlUiHeldOutItem | undefined,
) {
  return {
    schema_version: "futureagi.eval-card.v1",
    generated_at: new Date().toISOString(),
    environment: {
      id: env.id ?? null,
      name: env.name ?? null,
    },
    run: runDetail
      ? {
          run_ref: runDetail.run_ref,
          name: runDetail.name,
          trains: runDetail.trains,
          state: runDetail.state,
          lock: runDetail.lock,
          tiles: runDetail.tiles,
          rounds: runDetail.by_round.length,
        }
      : null,
    held_out: evaluation
      ? {
          evaluation_id: evaluation.evaluation_id,
          checkpoint: evaluation.checkpoint,
          state: evaluation.state,
          total: evaluation.total,
          graded: evaluation.graded,
          ungraded: evaluation.ungraded,
          pass_rate: evaluation.pass_rate,
          ci95: evaluation.ci95,
          mean_reward: evaluation.mean_reward ?? null,
          coverage_too_low: evaluation.coverage_too_low,
          harnesses: evaluation.harnesses ?? [],
          per_harness: evaluation.per_harness ?? null,
        }
      : null,
  };
}

function downloadJsonFile(filename: string, payload: unknown): void {
  const blob = new Blob([JSON.stringify(payload, null, 2)], {
    type: "application/json",
  });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  URL.revokeObjectURL(url);
}

export default function TrainingTab({ env }: TrainingTabProps) {
  const environmentId = env?.id;
  const {
    data: runsData,
    isLoading: runsLoading,
    error: runsError,
    refetch: refetchRuns,
  } = useRlTrainingRuns(environmentId);

  const runs: RlUiRunRow[] = runsData?.results ?? [];
  const [selectedRunRef, setSelectedRunRef] = useState<string>("");

  useEffect(() => {
    if (!runs.length) {
      setSelectedRunRef("");
      return;
    }
    setSelectedRunRef((prev) =>
      prev && runs.some((r) => r.run_ref === prev) ? prev : runs[0].run_ref,
    );
  }, [runs]);

  const {
    data: runDetail,
    isLoading: detailLoading,
    error: detailError,
    refetch: refetchDetail,
  } = useRlTrainingRunDetail(environmentId, selectedRunRef || undefined);

  const {
    data: heldOutData,
    isLoading: heldOutLoading,
    error: heldOutError,
    refetch: refetchHeldOut,
  } = useRlHeldOutEvaluations(
    environmentId,
    selectedRunRef ? { run: selectedRunRef } : undefined,
    {
      enabled: Boolean(
        environmentId && !runsLoading && (runs.length === 0 || selectedRunRef),
      ),
      refetchInterval: (query) => {
        const list = query.state.data?.results ?? [];
        return list.some((ev) => ev.state === "running" || ev.state === "pending")
          ? 5000
          : false;
      },
    },
  );

  const { data: attemptsData } = useRlAttempts(
    environmentId,
    selectedRunRef ? { run: selectedRunRef, page: 1, page_size: 20 } : undefined,
    { enabled: Boolean(environmentId && selectedRunRef) },
  );

  const heldOutList = heldOutData?.results ?? [];
  const selectedRow = runs.find((r) => r.run_ref === selectedRunRef);

  const handleDownloadEvalCard = (ev?: RlUiHeldOutItem) => {
    const targetEv = ev ?? heldOutList[0];
    const card = buildEvalCardJson(env, runDetail, targetEv);
    const suffix = targetEv?.checkpoint || runDetail?.run_ref || "eval-card";
    downloadJsonFile(`eval-card-${suffix}.json`, card);
  };

  if (runsLoading) {
    return (
      <Box sx={{ p: 3 }} data-testid="training-tab-loading">
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          Loading RL training runs…
        </Typography>
        <LinearProgress />
      </Box>
    );
  }

  if (runsError) {
    return (
      <Box sx={{ p: 3 }} data-testid="training-tab-error">
        <Alert
          severity="error"
          action={
            <Button size="small" color="inherit" onClick={() => refetchRuns()}>
              Retry
            </Button>
          }
        >
          Could not load RL training runs for this environment.
        </Alert>
      </Box>
    );
  }

  if (runs.length === 0) {
    return (
      <Box sx={{ p: 3 }} data-testid="training-tab-empty">
        <Stack spacing={2}>
          <Box
            sx={{
              p: 3,
              textAlign: "center",
              border: "1px dashed",
              borderColor: "divider",
              borderRadius: 1,
            }}
          >
            <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
              No RL training runs yet
            </Typography>
            <Typography variant="body2" color="text.secondary">
              Start a training session or Path B run against this locked environment to
              track pass-rate curves and blind held-out evaluations.
            </Typography>
          </Box>
          {environmentId && (
            <HeldOutPanel
              environmentId={environmentId}
              evaluations={heldOutList}
              isLoading={heldOutLoading}
              error={heldOutError}
              onRetry={() => refetchHeldOut()}
              onDownloadEvalCard={handleDownloadEvalCard}
            />
          )}
        </Stack>
      </Box>
    );
  }

  const totalScored =
    selectedRow?.scored ??
    (runDetail ? Math.max(0, runDetail.tiles.attempts - runDetail.tiles.not_scored) : 0);

  return (
    <Box sx={{ p: 2.5 }} data-testid="training-tab">
      <Stack direction={{ xs: "column", md: "row" }} spacing={2.5} alignItems="flex-start">
        {/* Run list */}
        <Box
          sx={{
            width: { xs: "100%", md: 280 },
            flexShrink: 0,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "background.paper",
            overflow: "hidden",
          }}
        >
          <Box sx={{ px: 1.5, py: 1.25, borderBottom: "1px solid", borderColor: "divider" }}>
            <Typography variant="subtitle2">Training runs ({runs.length})</Typography>
          </Box>
          <List dense disablePadding data-testid="training-run-list">
            {runs.map((run) => (
              <ListItemButton
                key={run.run_ref}
                selected={run.run_ref === selectedRunRef}
                onClick={() => setSelectedRunRef(run.run_ref)}
              >
                <ListItemText
                  primary={
                    <Stack
                      direction="row"
                      justifyContent="space-between"
                      alignItems="center"
                      spacing={1}
                    >
                      <Typography variant="body2" fontWeight={600} noWrap>
                        {run.name}
                      </Typography>
                      <Chip size="small" variant="outlined" label={run.state} />
                    </Stack>
                  }
                  secondary={
                    <Typography variant="caption" color="text.secondary" display="block">
                      {run.attempts} attempts · {formatPct(run.training_pass_rate)}
                    </Typography>
                  }
                />
              </ListItemButton>
            ))}
          </List>
        </Box>

        {/* Selected run detail */}
        <Stack spacing={2} sx={{ flex: 1, minWidth: 0, width: "100%" }}>
          {detailError ? (
            <Alert
              severity="error"
              action={
                <Button size="small" color="inherit" onClick={() => refetchDetail()}>
                  Retry
                </Button>
              }
            >
              Could not load run details.
            </Alert>
          ) : (
            <>
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                flexWrap="wrap"
                gap={1}
              >
                <Box>
                  <Typography variant="h6">
                    {runDetail?.name || selectedRow?.name || "Training run"}
                  </Typography>
                  <Typography variant="caption" color="text.secondary">
                    Trains: {runDetail?.trains || selectedRow?.trains || "model"}
                    {runDetail?.lock ? ` · Lock ${runDetail.lock.label}` : ""}
                    {attemptsData ? ` · ${attemptsData.count} recorded train attempts` : ""}
                  </Typography>
                </Box>
                <Button
                  size="small"
                  variant="outlined"
                  data-testid="download-run-eval-card-btn"
                  onClick={() => handleDownloadEvalCard()}
                >
                  Download Eval Card JSON
                </Button>
              </Stack>

              <Stack direction="row" spacing={1.5} flexWrap="wrap" useFlexGap>
                <Chip
                  variant="outlined"
                  label={`Training pass rate: ${formatPct(runDetail?.tiles.training_pass_rate ?? selectedRow?.training_pass_rate)}`}
                />
                <Chip
                  variant="outlined"
                  label={`Attempts: ${runDetail?.tiles.attempts ?? selectedRow?.attempts ?? 0}`}
                />
                <Chip variant="outlined" label={`Scored: ${totalScored}`} />
                <Chip
                  variant="outlined"
                  label={`Not scored: ${runDetail?.tiles.not_scored ?? selectedRow?.not_scored ?? 0}`}
                />
              </Stack>

              {!detailLoading && totalScored === 0 && (
                <Alert severity="info" data-testid="training-tab-zero-scored">
                  No scored attempts in this run yet. Pass rate will appear once graded
                  episodes arrive.
                </Alert>
              )}

              <TrainingCurve
                byRound={runDetail?.by_round ?? []}
                heldOut={runDetail?.held_out ?? []}
                isLoading={detailLoading}
              />

              {environmentId && (
                <HeldOutPanel
                  environmentId={environmentId}
                  runRef={selectedRunRef || null}
                  defaultTrains={
                    (runDetail?.trains || selectedRow?.trains) === "agent"
                      ? "agent"
                      : "model"
                  }
                  defaultCheckpoint={selectedRow?.last_checkpoint ?? ""}
                  evaluations={heldOutList}
                  isLoading={heldOutLoading}
                  error={heldOutError}
                  onRetry={() => refetchHeldOut()}
                  onDownloadEvalCard={handleDownloadEvalCard}
                />
              )}

              {environmentId && (
                <CompareCard
                  environmentId={environmentId}
                  runs={runs}
                  selectedRunRef={selectedRunRef || null}
                />
              )}
            </>
          )}
        </Stack>
      </Stack>
    </Box>
  );
}
