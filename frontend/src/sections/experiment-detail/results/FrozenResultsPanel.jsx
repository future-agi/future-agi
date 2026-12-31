import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  Divider,
  IconButton,
  Paper,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  serializeResultsRowsForFreeze,
  useFreezeResultsMutation,
  useFrozenSnapshotDetail,
  useFrozenSnapshots,
} from "src/api/develop/frozen-results";
import { shownRowOrder } from "./boardEntryLabel";

const STATUS_CHIP_COLOR = {
  improved: "success",
  regressed: "error",
  within_noise: "default",
  unchanged: "default",
  added: "info",
  removed: "warning",
};

const STATUS_LABEL = {
  improved: "Improved",
  regressed: "Regressed",
  within_noise: "Within noise",
  // Moved, and the evaluator does not say which way is better.
  changed: "Changed",
  unchanged: "Unchanged",
  added: "Added",
  removed: "Removed",
};

function formatScore(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return Number.isInteger(value) ? String(value) : value.toFixed(2);
}

function formatSignedDelta(delta) {
  if (typeof delta !== "number" || !Number.isFinite(delta)) return "—";
  const sign = delta > 0 ? "+" : "";
  return `${sign}${delta.toFixed(2)}`;
}

/** `+0.09 (Improved)`; without a score on both sides nothing was compared. */
function formatMove({ delta, status }) {
  if (delta == null) return "not compared";
  return `${formatSignedDelta(delta)} (${STATUS_LABEL[status] ?? status})`;
}

function formatScoresInline(scores, names = {}) {
  const entries = Object.entries(scores ?? {});
  if (!entries.length) return "—";
  return entries
    .map(([key, entry]) => {
      const val = entry && typeof entry === "object" ? entry.value : entry;
      return `${names[key] ?? key}: ${formatScore(val)}`;
    })
    .join(" · ");
}

function formatTimestamp(iso) {
  if (!iso) return "";
  const raw = String(iso);
  return raw.replace("T", " ").replace(/Z$/, " UTC");
}

function shortShaOf(snapshot) {
  if (!snapshot) return "";
  if (snapshot.short_sha) return snapshot.short_sha;
  if (typeof snapshot.digest_sha256 === "string") {
    return snapshot.digest_sha256.slice(0, 12);
  }
  return "";
}

/**
 * E753-6: Frozen Experiment Results Snapshot View & Regression Diff Comparison.
 * Lets users freeze an immutable SHA-256-digested results snapshot, inspect
 * stored snapshots, and compare any live/newer run side-by-side against a
 * frozen baseline with per-metric delta chips and a 1-click "Regressions only"
 * row filter.
 */
export default function FrozenResultsPanel({
  experimentId,
  runs = [],
  activeRunId = null,
  liveRows,
  liveMetrics,
  readOnly = false,
  onClose,
}) {
  const defaultFreezeRunId = activeRunId || runs[0]?.run_id || "";
  const [label, setLabel] = useState("");
  const [freezeRunId, setFreezeRunId] = useState(defaultFreezeRunId);
  const [selectedSnapshotId, setSelectedSnapshotId] = useState("");
  const [compareRunId, setCompareRunId] = useState("");
  const [regressionsOnly, setRegressionsOnly] = useState(false);
  const [actionError, setActionError] = useState(null);

  useEffect(() => {
    if (!freezeRunId && defaultFreezeRunId) {
      setFreezeRunId(defaultFreezeRunId);
    }
  }, [freezeRunId, defaultFreezeRunId]);

  const snapshotsQuery = useFrozenSnapshots(experimentId);
  const snapshots = useMemo(
    () => snapshotsQuery.data ?? [],
    [snapshotsQuery.data],
  );

  useEffect(() => {
    if (!snapshots.length) {
      if (selectedSnapshotId) setSelectedSnapshotId("");
      return;
    }
    if (
      !selectedSnapshotId ||
      !snapshots.some((s) => s.snapshot_id === selectedSnapshotId)
    ) {
      setSelectedSnapshotId(snapshots[0].snapshot_id);
    }
  }, [snapshots, selectedSnapshotId]);

  const activeSnapshot = useMemo(
    () =>
      snapshots.find((s) => s.snapshot_id === selectedSnapshotId) ??
      snapshots[0] ??
      null,
    [snapshots, selectedSnapshotId],
  );

  const detailQuery = useFrozenSnapshotDetail(
    experimentId,
    activeSnapshot?.snapshot_id ?? null,
    {
      compareRunId: compareRunId || null,
      enabled: Boolean(activeSnapshot?.snapshot_id && compareRunId),
    },
  );

  const freezeMutation = useFreezeResultsMutation(experimentId);

  const handleFreeze = async () => {
    setActionError(null);
    const targetRunId = freezeRunId || defaultFreezeRunId || undefined;
    try {
      const serializedRows = serializeResultsRowsForFreeze(
        liveRows,
        targetRunId,
      );
      const created = await freezeMutation.mutateAsync({
        runId: targetRunId,
        label,
        ...(serializedRows ? { rows: serializedRows } : {}),
        ...(liveMetrics ? { metrics: liveMetrics } : {}),
      });
      if (created?.snapshot_id) {
        setSelectedSnapshotId(created.snapshot_id);
      }
      setLabel("");
    } catch (err) {
      setActionError(
        err?.response?.data?.result ??
          err?.message ??
          "Couldn't freeze this snapshot. Try again.",
      );
    }
  };

  const diff = detailQuery.data?.diff ?? null;
  const displayedSnapshot = detailQuery.data?.snapshot ?? activeSnapshot;

  const visibleRows = useMemo(() => {
    const allRows = diff?.row_diffs ?? [];
    if (!regressionsOnly) return allRows;
    return allRows.filter((row) => row.regression_status === "regressed");
  }, [diff, regressionsOnly]);
  const metricNames = Object.fromEntries(
    (diff?.metric_deltas ?? []).map((m) => [m.metric_key, m.label]),
  );
  // The grid's own row numbers; a row outside the grid's view keeps its id.
  const rowNumbers = useMemo(
    () =>
      Object.fromEntries(
        (liveRows ?? []).map((r) => [
          r.example_id,
          shownRowOrder(r.row_order, true),
        ]),
      ),
    [liveRows],
  );

  return (
    <Box
      data-testid="frozen-results-panel"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 2,
        p: 2,
      }}
    >
      {/* Header */}
      <Stack direction="row" alignItems="center" justifyContent="space-between">
        <Box>
          <Typography variant="subtitle1" fontWeight={600}>
            Frozen results snapshots
          </Typography>
          <Typography variant="caption" color="text.secondary">
            Lock an immutable, SHA-256-digested baseline snapshot that later
            runs or dataset edits cannot alter.
          </Typography>
        </Box>
        {onClose && (
          <IconButton
            size="small"
            aria-label="Close frozen snapshots"
            onClick={onClose}
          >
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        )}
      </Stack>

      {/* Freeze snapshot action bar */}
      <Paper variant="outlined" sx={{ p: 1.5 }}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          spacing={1.25}
          alignItems={{ xs: "stretch", sm: "center" }}
        >
          <TextField
            size="small"
            label="Snapshot label"
            placeholder="e.g. Release candidate v1"
            value={label}
            disabled={readOnly || freezeMutation.isPending}
            onChange={(e) => setLabel(e.target.value)}
            sx={{ flex: 1 }}
          />
          {runs.length > 1 && (
            <TextField
              select
              size="small"
              label="Run to freeze"
              value={freezeRunId}
              disabled={readOnly || freezeMutation.isPending}
              onChange={(e) => setFreezeRunId(e.target.value)}
              SelectProps={{ native: true }}
              sx={{ minWidth: 170 }}
            >
              {runs.map((r) => (
                <option key={r.run_id} value={r.run_id}>
                  {r.label || r.run_id}
                </option>
              ))}
            </TextField>
          )}
          <Button
            variant="contained"
            size="small"
            disabled={readOnly || freezeMutation.isPending || !experimentId}
            startIcon={<Iconify icon="solar:lock-linear" width={14} />}
            onClick={handleFreeze}
          >
            {freezeMutation.isPending ? "Freezing…" : "Freeze snapshot"}
          </Button>
        </Stack>
        {actionError && (
          <Alert severity="error" sx={{ mt: 1 }}>
            {actionError}
          </Alert>
        )}
      </Paper>

      {/* Snapshot list & immutable detail */}
      {snapshotsQuery.isLoading ? (
        <Typography variant="body2" color="text.secondary">
          Loading frozen snapshots…
        </Typography>
      ) : snapshots.length === 0 ? (
        <Typography variant="body2" color="text.secondary">
          No frozen snapshots yet. Freeze the current run to lock an immutable
          baseline.
        </Typography>
      ) : (
        <Stack spacing={2}>
          {/* Snapshot selector chips */}
          <Stack direction="row" flexWrap="wrap" gap={1}>
            {snapshots.map((snap) => {
              const selected =
                snap.snapshot_id === displayedSnapshot?.snapshot_id;
              return (
                <Chip
                  key={snap.snapshot_id}
                  clickable
                  color={selected ? "primary" : "default"}
                  variant={selected ? "filled" : "outlined"}
                  icon={<Iconify icon="solar:lock-linear" width={13} />}
                  label={`${snap.label} (${snap.row_count ?? snap.rows?.length ?? 0} rows)`}
                  onClick={() => setSelectedSnapshotId(snap.snapshot_id)}
                />
              );
            })}
          </Stack>

          {/* Active immutable snapshot card */}
          {displayedSnapshot && (
            <Paper variant="outlined" sx={{ p: 1.5 }}>
              <Stack spacing={1.25}>
                <Stack
                  direction="row"
                  flexWrap="wrap"
                  alignItems="center"
                  justifyContent="space-between"
                  gap={1}
                >
                  <Typography variant="subtitle2" fontWeight={600}>
                    {displayedSnapshot.label}
                  </Typography>
                  <Chip
                    size="small"
                    variant="outlined"
                    color="info"
                    data-testid="frozen-immutable-badge"
                    icon={<Iconify icon="solar:lock-linear" width={13} />}
                    label={`Frozen · ${shortShaOf(displayedSnapshot)} · ${formatTimestamp(displayedSnapshot.created_at)}`}
                  />
                </Stack>
                <Typography variant="caption" color="text.secondary">
                  Immutable snapshot by{" "}
                  {displayedSnapshot.created_by || "System"} ·{" "}
                  {displayedSnapshot.row_count ??
                    displayedSnapshot.rows?.length ??
                    0}{" "}
                  rows locked.
                </Typography>
                {Object.keys(displayedSnapshot.metrics ?? {}).length > 0 && (
                  <Stack direction="row" flexWrap="wrap" gap={0.75}>
                    {Object.entries(displayedSnapshot.metrics).map(
                      ([key, meta]) => (
                        <Chip
                          key={key}
                          size="small"
                          variant="outlined"
                          label={`${meta?.label || key}: ${formatScore(meta?.score)}`}
                        />
                      ),
                    )}
                  </Stack>
                )}
              </Stack>
            </Paper>
          )}

          <Divider />

          {/* Regression diff comparison panel */}
          <Stack spacing={1.5}>
            <Stack
              direction={{ xs: "column", sm: "row" }}
              spacing={1.25}
              alignItems={{ xs: "stretch", sm: "center" }}
              justifyContent="space-between"
            >
              <Typography variant="subtitle2" fontWeight={600}>
                Regression diff vs frozen snapshot
              </Typography>
              <TextField
                select
                size="small"
                label="Compare against run"
                value={compareRunId}
                onChange={(e) => setCompareRunId(e.target.value)}
                SelectProps={{ native: true }}
                inputProps={{ "aria-label": "Compare against run" }}
                sx={{ minWidth: 220 }}
              >
                <option value="">Select a candidate run…</option>
                {runs.map((r) => (
                  <option key={r.run_id} value={r.run_id}>
                    {r.label || r.run_id}
                  </option>
                ))}
              </TextField>
            </Stack>

            {detailQuery.isLoading && compareRunId && (
              <Typography variant="body2" color="text.secondary">
                Computing regression diff…
              </Typography>
            )}

            {detailQuery.isError && (
              <Alert severity="error">
                Couldn&apos;t compute regression diff for the selected run.
              </Alert>
            )}

            {diff && (
              <Stack spacing={1.5}>
                {/* Metric delta chips */}
                <Stack direction="row" flexWrap="wrap" gap={0.75}>
                  {(diff.metric_deltas ?? []).map((m) => (
                    <Chip
                      key={m.metric_key}
                      size="small"
                      data-testid={`metric-delta-${m.metric_key}`}
                      data-status={m.status}
                      color={STATUS_CHIP_COLOR[m.status] ?? "default"}
                      variant={
                        m.status === "within_noise" ? "outlined" : "filled"
                      }
                      label={`${m.label || m.metric_key}: ${formatMove(m)}`}
                    />
                  ))}
                </Stack>

                {/* Regression summary counts + 1-click Regressions only toggle */}
                <Stack
                  direction="row"
                  flexWrap="wrap"
                  alignItems="center"
                  justifyContent="space-between"
                  gap={1}
                  data-testid="diff-summary"
                >
                  <Stack direction="row" flexWrap="wrap" gap={1}>
                    <Chip
                      size="small"
                      color="error"
                      variant="outlined"
                      data-testid="summary-regressed"
                      label={`Regressed: ${diff.summary?.regressed_count ?? 0}`}
                    />
                    <Chip
                      size="small"
                      color="success"
                      variant="outlined"
                      data-testid="summary-improved"
                      label={`Improved: ${diff.summary?.improved_count ?? 0}`}
                    />
                    {(diff.summary?.changed_count ?? 0) > 0 && (
                      <Chip
                        size="small"
                        variant="outlined"
                        data-testid="summary-changed"
                        title="A score moved, and its evaluator does not say whether higher or lower is better."
                        label={`Changed: ${diff.summary.changed_count}`}
                      />
                    )}
                    <Chip
                      size="small"
                      variant="outlined"
                      data-testid="summary-unchanged"
                      label={`Unchanged: ${diff.summary?.unchanged_count ?? 0}`}
                    />
                    {(diff.summary?.added_count ?? 0) > 0 && (
                      <Chip
                        size="small"
                        color="info"
                        variant="outlined"
                        label={`Added: ${diff.summary.added_count}`}
                      />
                    )}
                    {(diff.summary?.removed_count ?? 0) > 0 && (
                      <Chip
                        size="small"
                        color="warning"
                        variant="outlined"
                        label={`Removed: ${diff.summary.removed_count}`}
                      />
                    )}
                  </Stack>

                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    aria-pressed={regressionsOnly}
                    data-testid="regressions-only-toggle"
                    onClick={() => setRegressionsOnly((v) => !v)}
                    sx={{
                      borderColor: regressionsOnly ? "text.primary" : "divider",
                      ...(regressionsOnly && {
                        bgcolor: "action.selected",
                        color: "text.primary",
                      }),
                    }}
                  >
                    Regressions only
                  </Button>
                </Stack>

                {/* Side-by-side baseline vs candidate row table */}
                <TableContainer component={Paper} variant="outlined">
                  <Table size="small" data-testid="regression-diff-table">
                    <TableHead>
                      <TableRow>
                        <TableCell>Row</TableCell>
                        <TableCell>Frozen baseline</TableCell>
                        <TableCell>Candidate run</TableCell>
                        <TableCell>Delta</TableCell>
                        <TableCell>Status</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {visibleRows.length === 0 ? (
                        <TableRow>
                          <TableCell colSpan={5}>
                            <Typography variant="body2" color="text.secondary">
                              {regressionsOnly
                                ? "No regressed rows found against this frozen snapshot."
                                : "No rows in this diff."}
                            </Typography>
                          </TableCell>
                        </TableRow>
                      ) : (
                        visibleRows.map((row) => (
                          <TableRow
                            key={row.example_id}
                            data-testid={`diff-row-${row.example_id}`}
                            data-status={row.regression_status}
                          >
                            <TableCell>
                              {rowNumbers[row.example_id] ?? row.example_id}
                            </TableCell>
                            <TableCell>
                              {formatScoresInline(
                                row.baseline_scores,
                                metricNames,
                              )}
                            </TableCell>
                            <TableCell>
                              {formatScoresInline(
                                row.candidate_scores,
                                metricNames,
                              )}
                            </TableCell>
                            <TableCell>
                              {formatSignedDelta(row.delta)}
                            </TableCell>
                            <TableCell>
                              <Chip
                                size="small"
                                color={
                                  STATUS_CHIP_COLOR[row.regression_status] ??
                                  "default"
                                }
                                label={
                                  STATUS_LABEL[row.regression_status] ??
                                  row.regression_status
                                }
                              />
                            </TableCell>
                          </TableRow>
                        ))
                      )}
                    </TableBody>
                  </Table>
                </TableContainer>
              </Stack>
            )}
          </Stack>
        </Stack>
      )}
    </Box>
  );
}

FrozenResultsPanel.propTypes = {
  experimentId: PropTypes.string.isRequired,
  runs: PropTypes.arrayOf(
    PropTypes.shape({
      run_id: PropTypes.string.isRequired,
      label: PropTypes.string,
    }),
  ),
  activeRunId: PropTypes.string,
  liveRows: PropTypes.array,
  liveMetrics: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
  readOnly: PropTypes.bool,
  onClose: PropTypes.func,
};
