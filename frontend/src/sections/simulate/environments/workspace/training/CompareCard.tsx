import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Box,
  Chip,
  LinearProgress,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import {
  type RlUiRunRow,
  useRlCompare,
} from "src/api/simulate-environments/rlTraining";

export interface CompareCardProps {
  environmentId: string;
  runs: RlUiRunRow[];
  selectedRunRef?: string | null;
}

function formatPct(rate: number | null | undefined): string {
  if (rate == null || !Number.isFinite(rate)) return "—";
  return `${(rate * 100).toFixed(1)}%`;
}

function formatDelta(delta: number | null | undefined): string {
  if (delta == null || !Number.isFinite(delta)) return "—";
  const pp = (delta * 100).toFixed(1);
  return `${delta >= 0 ? "+" : ""}${pp} pp`;
}

function verdictColor(
  verdict: string | null | undefined,
): "success" | "error" | "default" {
  if (verdict === "improved") return "success";
  if (verdict === "worse") return "error";
  return "default";
}

export default function CompareCard({
  environmentId,
  runs,
  selectedRunRef = null,
}: CompareCardProps) {
  const compatibleRuns = useMemo(() => {
    const selected = runs.find((r) => r.run_ref === selectedRunRef);
    const kind = selected?.trains ?? runs[0]?.trains;
    if (!kind) return [];
    return runs.filter((r) => r.trains === kind);
  }, [runs, selectedRunRef]);

  const [baseRef, setBaseRef] = useState<string>("");
  const [trainedRef, setTrainedRef] = useState<string>("");

  useEffect(() => {
    if (compatibleRuns.length < 2) {
      setBaseRef("");
      setTrainedRef("");
      return;
    }
    const defaultTrained =
      selectedRunRef && compatibleRuns.some((r) => r.run_ref === selectedRunRef)
        ? selectedRunRef
        : compatibleRuns[0].run_ref;
    const defaultBase =
      compatibleRuns[compatibleRuns.length - 1].run_ref === defaultTrained
        ? compatibleRuns[0].run_ref
        : compatibleRuns[compatibleRuns.length - 1].run_ref;
    setBaseRef((prev) =>
      prev && compatibleRuns.some((r) => r.run_ref === prev) ? prev : defaultBase,
    );
    setTrainedRef((prev) =>
      prev && compatibleRuns.some((r) => r.run_ref === prev)
        ? prev
        : defaultTrained,
    );
  }, [compatibleRuns, selectedRunRef]);

  const canCompare =
    Boolean(baseRef && trainedRef) && baseRef !== trainedRef;
  const { data, isLoading, error } = useRlCompare(
    environmentId,
    canCompare ? { runs: `${baseRef},${trainedRef}` } : {},
    { enabled: canCompare },
  );

  return (
    <Box
      data-testid="compare-card"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        p: 2,
      }}
    >
      <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
        Base vs trained comparison
      </Typography>
      <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 1.5 }}>
        Compares two compatible training runs using the server verdict.
      </Typography>

      {compatibleRuns.length < 2 ? (
        <Typography
          variant="body2"
          color="text.secondary"
          data-testid="compare-insufficient-runs"
        >
          At least two compatible training runs are needed to compare checkpoints.
        </Typography>
      ) : (
        <Stack spacing={1.5}>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
            <TextField
              size="small"
              select
              label="Base run"
              value={baseRef}
              onChange={(e) => setBaseRef(e.target.value)}
              fullWidth
            >
              {compatibleRuns.map((r) => (
                <MenuItem key={r.run_ref} value={r.run_ref}>
                  {r.name}
                  {r.last_checkpoint ? ` (${r.last_checkpoint})` : ""}
                </MenuItem>
              ))}
            </TextField>
            <TextField
              size="small"
              select
              label="Trained run"
              value={trainedRef}
              onChange={(e) => setTrainedRef(e.target.value)}
              fullWidth
            >
              {compatibleRuns.map((r) => (
                <MenuItem key={r.run_ref} value={r.run_ref}>
                  {r.name}
                  {r.last_checkpoint ? ` (${r.last_checkpoint})` : ""}
                </MenuItem>
              ))}
            </TextField>
          </Stack>

          {!canCompare ? (
            <Typography variant="body2" color="text.secondary">
              Select two distinct runs to compare.
            </Typography>
          ) : isLoading ? (
            <LinearProgress data-testid="compare-loading" />
          ) : error ? (
            <Alert severity="error" data-testid="compare-error">
              Could not load comparison.
            </Alert>
          ) : data ? (
            <Stack spacing={1.25} data-testid="compare-result">
              <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap">
                <Chip
                  size="small"
                  color={verdictColor(
                    data.headline.basis === "held_out"
                      ? data.headline.verdict
                      : data.headline.training.verdict,
                  )}
                  data-testid="compare-verdict"
                  label={
                    data.headline.basis === "held_out"
                      ? `Held-out verdict: ${data.headline.verdict}`
                      : `Verdict: ${data.headline.verdict} (training: ${data.headline.training.verdict})`
                  }
                />
                <Typography variant="body2" fontWeight={600}>
                  Delta ({data.headline.basis}): {formatDelta(data.headline.delta)}
                </Typography>
              </Stack>

              <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
                {data.runs.map((item, idx) => (
                  <Box
                    key={item.run_ref}
                    sx={{
                      flex: 1,
                      p: 1.25,
                      borderRadius: 1,
                      border: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Typography variant="caption" color="text.secondary">
                      {idx === 0 ? "Base" : "Trained"}
                    </Typography>
                    <Typography variant="subtitle2">{item.name}</Typography>
                    <Typography variant="body2">
                      Training pass rate: {formatPct(item.training_pass_rate)}
                    </Typography>
                    <Typography variant="body2">
                      Held-out pass rate:{" "}
                      {item.held_out
                        ? `${formatPct(item.held_out.pass_rate)} (${item.held_out.checkpoint})`
                        : "Not evaluated"}
                    </Typography>
                  </Box>
                ))}
              </Stack>

              <Typography variant="caption" color="text.secondary">
                Training scenarios — Better: {data.counts.better} · Worse:{" "}
                {data.counts.worse} · Same: {data.counts.same} · Too few:{" "}
                {data.counts.too_few}
              </Typography>
            </Stack>
          ) : null}
        </Stack>
      )}
    </Box>
  );
}
