import { useState } from "react";
import { zodResolver } from "@hookform/resolvers/zod";
import {
  Alert,
  Box,
  Button,
  Chip,
  Collapse,
  LinearProgress,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { useForm } from "react-hook-form";
import { getApiErrorText } from "src/utils/apiError";
import {
  type RlUiHeldOutItem,
  useStartRlHeldOutEvaluation,
} from "src/api/simulate-environments/rlTraining";
import { type HeldOutFormValues, heldOutFormSchema } from "./heldOutFormSchema";
import StartHeldOutForm from "./StartHeldOutForm";

export interface HeldOutPanelProps {
  environmentId: string;
  runRef?: string | null;
  defaultTrains?: "model" | "agent";
  defaultCheckpoint?: string | null;
  evaluations: RlUiHeldOutItem[];
  isLoading?: boolean;
  error?: unknown;
  onRetry?: () => void;
  onDownloadEvalCard?: (ev: RlUiHeldOutItem) => void;
}

function formatPct(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${(value * 100).toFixed(1)}%`;
}

function formatCi(ci95: number[] | null | undefined): string {
  if (!ci95 || ci95.length !== 2) return "—";
  return `${formatPct(ci95[0])} – ${formatPct(ci95[1])}`;
}

function stateColor(
  state: string,
): "success" | "warning" | "error" | "info" | "default" {
  if (state === "finished" || state === "completed") return "success";
  if (state === "running" || state === "pending") return "info";
  if (state === "failed") return "error";
  if (state === "cancelled" || state === "canceled") return "warning";
  return "default";
}

function startErrorMessage(err: unknown): string | null {
  if (!err) return null;
  return getApiErrorText(err) || "Could not start blind evaluation.";
}

export default function HeldOutPanel({
  environmentId,
  runRef = null,
  defaultTrains = "model",
  defaultCheckpoint = "",
  evaluations,
  isLoading = false,
  error = null,
  onRetry,
  onDownloadEvalCard,
}: HeldOutPanelProps) {
  const [formOpen, setFormOpen] = useState(false);
  const startMutation = useStartRlHeldOutEvaluation(environmentId);
  // Kept here, not in the collapsed form, so the endpoint and model typed for
  // one evaluation are still there for the next.
  const form = useForm<HeldOutFormValues>({
    resolver: zodResolver(heldOutFormSchema),
    defaultValues: {
      checkpoint: defaultCheckpoint || "",
      trains: defaultTrains,
      trials: 1,
      baseUrl: "",
      model: "",
      apiKey: "",
    },
  });

  const openForm = () => {
    form.setValue("checkpoint", defaultCheckpoint || "");
    form.setValue("trains", defaultTrains);
    setFormOpen(true);
  };

  const closeForm = () => {
    form.clearErrors();
    // A start still on its way keeps the button disabled when reopened.
    if (!startMutation.isPending) startMutation.reset();
    setFormOpen(false);
  };

  const handleSubmit = form.handleSubmit(
    async ({ checkpoint, trains, trials, baseUrl, apiKey, model }) => {
      try {
        await startMutation.mutateAsync({
          checkpoint,
          trains,
          trials,
          ...(runRef ? { run_ref: runRef } : {}),
          policy: {
            base_url: baseUrl,
            api_key: apiKey,
            ...(model ? { model } : {}),
          },
        });
      } catch {
        return;
      }
      form.setValue("apiKey", "");
      setFormOpen(false);
    },
    () => startMutation.reset(),
  );

  return (
    <Box
      data-testid="held-out-panel"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        p: 2,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        gap={1}
        sx={{ mb: 1.5 }}
      >
        <Box>
          <Typography variant="subtitle2">
            Held-out blind evaluations
          </Typography>
          <Typography variant="caption" color="text.secondary">
            Evaluated on the hidden test split; test task names are never
            disclosed.
          </Typography>
        </Box>
        <Button
          size="small"
          variant="contained"
          data-testid="start-blind-eval-btn"
          onClick={formOpen ? closeForm : openForm}
        >
          {formOpen ? "Cancel" : "Start blind evaluation"}
        </Button>
      </Stack>

      <Collapse in={formOpen}>
        <StartHeldOutForm
          form={form}
          isStarting={startMutation.isPending}
          startError={startErrorMessage(startMutation.error)}
          onSubmit={handleSubmit}
          onClose={closeForm}
        />
      </Collapse>

      {error ? (
        <Alert
          severity="error"
          action={
            onRetry ? (
              <Button size="small" color="inherit" onClick={onRetry}>
                Retry
              </Button>
            ) : undefined
          }
        >
          Could not load held-out evaluations.
        </Alert>
      ) : isLoading ? (
        <LinearProgress data-testid="held-out-loading" />
      ) : evaluations.length === 0 ? (
        <Typography
          variant="body2"
          color="text.secondary"
          data-testid="held-out-empty"
          sx={{ py: 1 }}
        >
          No blind held-out evaluations yet for this selection.
        </Typography>
      ) : (
        <Stack spacing={1.5}>
          {evaluations.map((ev) => {
            const doneCount = ev.graded + ev.ungraded;
            const progress =
              ev.total > 0
                ? Math.min(100, Math.round((doneCount / ev.total) * 100))
                : 0;
            const perHarnessEntries = ev.per_harness
              ? Object.entries(ev.per_harness)
              : [];

            return (
              <Box
                key={ev.evaluation_id}
                data-testid={`held-out-row-${ev.evaluation_id}`}
                sx={{
                  p: 1.5,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  flexWrap="wrap"
                  gap={1}
                >
                  <Stack
                    direction="row"
                    spacing={1}
                    alignItems="center"
                    flexWrap="wrap"
                  >
                    <Typography
                      variant="subtitle2"
                      sx={{ fontFamily: "monospace" }}
                    >
                      {ev.checkpoint}
                    </Typography>
                    <Chip
                      size="small"
                      color={stateColor(ev.state)}
                      label={ev.state}
                    />
                    {ev.coverage_too_low && (
                      <Chip
                        size="small"
                        color="warning"
                        variant="outlined"
                        data-testid="held-out-low-coverage"
                        label="Low coverage — score withheld"
                      />
                    )}
                  </Stack>
                  <Stack direction="row" spacing={1.5} alignItems="center">
                    <Typography variant="body2" fontWeight={600}>
                      Pass rate: {formatPct(ev.pass_rate)}
                    </Typography>
                    <Typography variant="caption" color="text.secondary">
                      95% CI: {formatCi(ev.ci95)}
                    </Typography>
                    {ev.mean_reward != null && (
                      <Typography variant="caption" color="text.secondary">
                        Mean reward: {ev.mean_reward.toFixed(4)}
                      </Typography>
                    )}
                    {onDownloadEvalCard && (
                      <Button
                        size="small"
                        variant="outlined"
                        data-testid="download-eval-card-btn"
                        onClick={() => onDownloadEvalCard(ev)}
                      >
                        Download Eval Card JSON
                      </Button>
                    )}
                  </Stack>
                </Stack>

                {ev.state === "running" && (
                  <Box sx={{ mt: 1 }}>
                    <LinearProgress variant="determinate" value={progress} />
                  </Box>
                )}

                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ display: "block", mt: 0.75 }}
                >
                  Graded: {ev.graded}/{ev.total} · Running: {ev.running} ·
                  Waiting: {ev.waiting} · Ungraded: {ev.ungraded}
                  {ev.eta_seconds != null ? ` · ETA ~${ev.eta_seconds}s` : ""}
                </Typography>

                {perHarnessEntries.length > 0 && (
                  <Table
                    size="small"
                    sx={{ mt: 1 }}
                    data-testid="per-harness-table"
                  >
                    <TableHead>
                      <TableRow>
                        <TableCell>Harness</TableCell>
                        <TableCell>Graded</TableCell>
                        <TableCell>Passed</TableCell>
                        <TableCell>Ungraded</TableCell>
                        <TableCell>Pass rate</TableCell>
                        <TableCell>95% CI</TableCell>
                        <TableCell>Mean tool calls</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {perHarnessEntries.map(([name, stats]) => (
                        <TableRow key={name}>
                          <TableCell sx={{ fontFamily: "monospace" }}>
                            {name}
                          </TableCell>
                          <TableCell>{stats.graded}</TableCell>
                          <TableCell>{stats.passed}</TableCell>
                          <TableCell>{stats.ungraded}</TableCell>
                          <TableCell>{formatPct(stats.pass_rate)}</TableCell>
                          <TableCell>
                            {formatCi(stats.pass_rate_wilson_95)}
                          </TableCell>
                          <TableCell>
                            {stats.mean_tool_calls != null
                              ? stats.mean_tool_calls.toFixed(1)
                              : "—"}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </Box>
            );
          })}
        </Stack>
      )}
    </Box>
  );
}
