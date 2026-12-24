import { type FormEvent, useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  Collapse,
  LinearProgress,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import {
  type RlUiHeldOutItem,
  useStartRlHeldOutEvaluation,
} from "src/api/simulate-environments/rlTraining";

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
  const [checkpoint, setCheckpoint] = useState(defaultCheckpoint || "");
  const [trains, setTrains] = useState<"model" | "agent">(defaultTrains);
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState("");
  const [trials, setTrials] = useState(1);
  const [submitError, setSubmitError] = useState<string | null>(null);

  useEffect(() => {
    if (!formOpen) {
      setCheckpoint(defaultCheckpoint || "");
      setTrains(defaultTrains);
    }
  }, [defaultCheckpoint, defaultTrains, formOpen]);

  const startMutation = useStartRlHeldOutEvaluation(environmentId);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setSubmitError(null);
    if (!checkpoint.trim() || !baseUrl.trim() || !apiKey.trim()) {
      setSubmitError("Checkpoint ID, policy base URL, and API key are required.");
      return;
    }
    try {
      await startMutation.mutateAsync({
        checkpoint: checkpoint.trim(),
        trains,
        trials,
        ...(runRef ? { run_ref: runRef } : {}),
        policy: {
          base_url: baseUrl.trim(),
          api_key: apiKey.trim(),
          ...(model.trim() ? { model: model.trim() } : {}),
        },
      });
      setApiKey("");
      setFormOpen(false);
    } catch (err: unknown) {
      const msg =
        (err as { response?: { data?: { message?: string } }; message?: string })
          ?.response?.data?.message ||
        (err as { message?: string })?.message ||
        "Could not start blind evaluation.";
      setSubmitError(msg);
    }
  };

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
          <Typography variant="subtitle2">Held-out blind evaluations</Typography>
          <Typography variant="caption" color="text.secondary">
            Evaluated on the hidden test split; test task names are never disclosed.
          </Typography>
        </Box>
        <Button
          size="small"
          variant="contained"
          data-testid="start-blind-eval-btn"
          onClick={() => setFormOpen((prev) => !prev)}
        >
          {formOpen ? "Cancel" : "Start blind evaluation"}
        </Button>
      </Stack>

      <Collapse in={formOpen}>
        <Box
          component="form"
          onSubmit={handleSubmit}
          data-testid="start-blind-eval-form"
          sx={{
            mb: 2,
            p: 1.5,
            borderRadius: 1,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.default",
          }}
        >
          <Stack spacing={1.5}>
            <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
              <TextField
                size="small"
                label="Checkpoint ID"
                value={checkpoint}
                onChange={(e) => setCheckpoint(e.target.value)}
                required
                fullWidth
              />
              <TextField
                size="small"
                select
                label="Mode"
                value={trains}
                onChange={(e) => setTrains(e.target.value as "model" | "agent")}
                sx={{ minWidth: 160 }}
              >
                <MenuItem value="model">Policy only (model)</MenuItem>
                <MenuItem value="agent">Hosted agent</MenuItem>
              </TextField>
              <TextField
                size="small"
                type="number"
                label="Trials"
                value={trials}
                inputProps={{ min: 1, max: 3 }}
                onChange={(e) =>
                  setTrials(Math.max(1, Math.min(3, Number(e.target.value) || 1)))
                }
                sx={{ width: 100 }}
              />
            </Stack>
            <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
              <TextField
                size="small"
                label="Policy endpoint base URL"
                placeholder="https://policy.example.com/v1"
                value={baseUrl}
                onChange={(e) => setBaseUrl(e.target.value)}
                required
                fullWidth
              />
              <TextField
                size="small"
                label="Model name"
                value={model}
                onChange={(e) => setModel(e.target.value)}
                required={trains === "model"}
                fullWidth
              />
              <TextField
                size="small"
                type="password"
                label="Policy API key"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                required
                fullWidth
              />
            </Stack>
            {submitError && <Alert severity="error">{submitError}</Alert>}
            <Stack direction="row" justifyContent="flex-end" spacing={1}>
              <Button
                size="small"
                variant="outlined"
                onClick={() => setFormOpen(false)}
              >
                Close
              </Button>
              <Button
                size="small"
                type="submit"
                variant="contained"
                disabled={startMutation.isPending}
              >
                {startMutation.isPending ? "Starting…" : "Run blind evaluation"}
              </Button>
            </Stack>
          </Stack>
        </Box>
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
              ev.total > 0 ? Math.min(100, Math.round((doneCount / ev.total) * 100)) : 0;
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
                  <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap">
                    <Typography variant="subtitle2" sx={{ fontFamily: "monospace" }}>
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
                  Graded: {ev.graded}/{ev.total} · Running: {ev.running} · Waiting:{" "}
                  {ev.waiting} · Ungraded: {ev.ungraded}
                  {ev.eta_seconds != null ? ` · ETA ~${ev.eta_seconds}s` : ""}
                </Typography>

                {perHarnessEntries.length > 0 && (
                  <Table size="small" sx={{ mt: 1 }} data-testid="per-harness-table">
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
                          <TableCell sx={{ fontFamily: "monospace" }}>{name}</TableCell>
                          <TableCell>{stats.graded}</TableCell>
                          <TableCell>{stats.passed}</TableCell>
                          <TableCell>{stats.ungraded}</TableCell>
                          <TableCell>{formatPct(stats.pass_rate)}</TableCell>
                          <TableCell>{formatCi(stats.pass_rate_wilson_95)}</TableCell>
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
