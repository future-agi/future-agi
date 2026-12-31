import { useState } from "react";
import PropTypes from "prop-types";
import { LoadingButton } from "@mui/lab";
import {
  Box,
  LinearProgress,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Section from "src/components/section";
import MetricStrip from "src/components/metric-strip";
import { LoadingScreen } from "src/components/loading-screen";
import Iconify from "src/components/iconify";
import {
  annotationQueueEndpoints,
  downloadStoredExport,
  useQueueAnalytics,
  waitForExportJob,
} from "src/api/annotation-queues/annotation-queues";
import { useDatasetRuns } from "src/api/develop/runs";
import { runTitle } from "src/sections/common/Runs/runLabel";
import { fDateTime } from "src/utils/format-time";
import { importWithRecovery } from "src/utils/chunkRecovery";

const EXPORT_TOO_LARGE_MESSAGE =
  "This queue has too many items to export in one file. Use Export > Export to Dataset at the top of the page to export them all.";

function StatusBar({ statusBreakdown, total }) {
  if (!total) return null;
  const segments = [
    { key: "completed", color: "success.main", label: "Completed" },
    { key: "in_review", color: "warning.main", label: "In Review" },
    { key: "needs_changes", color: "error.main", label: "Needs Changes" },
    { key: "resubmitted", color: "secondary.main", label: "Resubmitted" },
    { key: "in_progress", color: "primary.main", label: "In Progress" },
    { key: "pending", color: "info.main", label: "Pending Annotation" },
    { key: "skipped", color: "text.disabled", label: "Skipped" },
  ];

  return (
    <Box>
      <Typography variant="subtitle2" sx={{ mb: 1 }}>
        Status Breakdown
      </Typography>
      <Box
        sx={{
          display: "flex",
          height: 24,
          borderRadius: "4px",
          overflow: "hidden",
        }}
      >
        {segments.map((seg) => {
          const count = statusBreakdown[seg.key] || 0;
          const pct = (count / total) * 100;
          if (!pct) return null;
          return (
            <Box
              key={seg.key}
              sx={{
                width: `${pct}%`,
                bgcolor: seg.color,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
              }}
            >
              {pct > 10 && (
                <Typography
                  variant="caption"
                  sx={{ color: "common.white", fontSize: 11 }}
                >
                  {count}
                </Typography>
              )}
            </Box>
          );
        })}
      </Box>
      <Stack
        direction="row"
        spacing={2}
        useFlexGap
        flexWrap="wrap"
        sx={{ mt: 1 }}
      >
        {segments.map((seg) => (
          <Stack
            key={seg.key}
            direction="row"
            alignItems="center"
            spacing={0.5}
          >
            <Box
              sx={{
                width: 10,
                height: 10,
                borderRadius: "50%",
                bgcolor: seg.color,
              }}
            />
            <Typography variant="caption">
              {seg.label}: {statusBreakdown[seg.key] || 0}
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

StatusBar.propTypes = {
  statusBreakdown: PropTypes.object.isRequired,
  total: PropTypes.number,
};

function formatLabelValue(val) {
  try {
    const parsed =
      typeof val === "string" && val.startsWith("{") ? JSON.parse(val) : val;
    if (typeof parsed === "object" && parsed !== null) {
      if (parsed.selected != null) {
        if (Array.isArray(parsed.selected)) {
          return parsed.selected.length > 0 ? parsed.selected.join(", ") : "—";
        }
        return String(parsed.selected);
      }
      if ("text" in parsed) {
        return parsed.text ? String(parsed.text) : "—";
      }
      if (parsed.rating != null) return `${parsed.rating} stars`;
      if ("value" in parsed) {
        if (parsed.value === "up") return "👍 Up";
        if (parsed.value === "down") return "👎 Down";
        return parsed.value == null ? "—" : String(parsed.value);
      }
    }
  } catch {
    /* fall through */
  }
  return String(val);
}

/**
 * The runs that the stored A and B stand for in an experiment's pairwise
 * review (`review` of the queue), as `{A: "#12 Plain bot", B: "#3 Loud bot"}`;
 * empty for any other queue. A blind review names them to its managers only,
 * who set it up; its page letters the answers by their place (blindSides.js),
 * so the letters would mean something else here.
 */
function useReviewedRuns(review, isManager) {
  const pairwise = review?.mode === "pairwise";
  const named = pairwise && (isManager || !review.blind);
  const { data } = useDatasetRuns(review?.dataset_id, { enabled: named });
  if (!pairwise) return {};
  const title = (id) =>
    runTitle((data?.results ?? []).find((run) => run.run_id === id));
  return {
    A: title(review.run_a) || (review.blind ? "Run 1" : "A"),
    B: title(review.run_b) || (review.blind ? "Run 2" : "B"),
  };
}

function LabelDistribution({ labelDistribution, reviewedRuns }) {
  const labels = Object.entries(labelDistribution || {});
  if (!labels.length) return null;

  return (
    <Box>
      <Typography variant="subtitle2" sx={{ mb: 1 }}>
        Label Distribution
      </Typography>
      <Stack spacing={2}>
        {labels.map(([id, label]) => {
          const entries = Object.entries(label.values || {});
          const total = entries.reduce((s, [, c]) => s + c, 0);
          return (
            <Section variant="panel" key={id}>
              <Typography variant="subtitle2" sx={{ mb: 1 }}>
                {label.name}
                <Typography
                  component="span"
                  variant="caption"
                  color="text.secondary"
                  sx={{ ml: 1 }}
                >
                  ({label.type})
                </Typography>
              </Typography>
              <Stack spacing={0.5}>
                {entries.map(([val, count]) => (
                  <Stack
                    key={val}
                    direction="row"
                    alignItems="center"
                    spacing={1}
                  >
                    <Typography
                      variant="body2"
                      sx={{ minWidth: 120, fontSize: 11 }}
                    >
                      {/* Another label can have an A of its own. */}
                      {(label.kind === "pairwise" &&
                        reviewedRuns[formatLabelValue(val)]) ||
                        formatLabelValue(val)}
                    </Typography>
                    <LinearProgress
                      variant="determinate"
                      value={total ? (count / total) * 100 : 0}
                      sx={{ flex: 1, height: 6, borderRadius: 3 }}
                    />
                    <Typography
                      variant="caption"
                      sx={{ minWidth: 30, textAlign: "right" }}
                    >
                      {count}
                    </Typography>
                  </Stack>
                ))}
              </Stack>
            </Section>
          );
        })}
      </Stack>
    </Box>
  );
}

LabelDistribution.propTypes = {
  labelDistribution: PropTypes.object,
  reviewedRuns: PropTypes.object.isRequired,
};

export default function QueueAnalyticsTab({ queueId, review, isManager }) {
  const { data: analytics, isLoading } = useQueueAnalytics(queueId);
  const reviewedRuns = useReviewedRuns(review, isManager);
  // Format of the export in flight ("json" / "csv"), or null when idle.
  const [exporting, setExporting] = useState(null);

  if (isLoading) {
    return <LoadingScreen variant="orbit" sx={{ minHeight: "50vh" }} />;
  }

  if (!analytics) return null;

  const {
    throughput,
    annotator_performance,
    label_distribution,
    status_breakdown,
    total,
  } = analytics;
  // camelCase alternatives
  const annotatorPerf =
    annotator_performance || analytics.annotatorPerformance || [];
  const labelDist = label_distribution || analytics.labelDistribution || {};
  const statusBreak = status_breakdown || analytics.statusBreakdown || {};
  const tp = throughput || {};

  const completionPct = total
    ? Math.round(((statusBreak.completed || 0) / total) * 100)
    : 0;

  const handleExport = async (format) => {
    if (exporting) return;
    setExporting(format);
    try {
      const { default: axiosInstance } = await importWithRecovery(
        () => import("src/utils/axios"),
      );
      const response = await axiosInstance.get(
        annotationQueueEndpoints.export(queueId),
        { params: { export_format: format }, responseType: "blob" },
      );

      // A queue over the sync cap answers 202 with a job id instead of the
      // file. The request asked for a blob, so that JSON arrives as a Blob and
      // has to be read before it can be told apart from an actual export.
      if (response.status === 202) {
        const scheduled = JSON.parse(await response.data.text());
        if (
          typeof scheduled?.job_id !== "string" ||
          !scheduled.job_id.trim() ||
          typeof scheduled?.message !== "string" ||
          !scheduled.message.trim()
        ) {
          throw new Error(
            "Invalid export scheduling response. Please try again.",
          );
        }
        const { enqueueSnackbar } = await importWithRecovery(
          () => import("notistack"),
        );
        enqueueSnackbar(scheduled.message, { variant: "info" });
        const job = await waitForExportJob(
          axiosInstance,
          queueId,
          scheduled.job_id,
        );
        await downloadStoredExport(
          axiosInstance,
          job,
          `queue-export.${format}`,
        );
        enqueueSnackbar("Export ready", { variant: "success" });
        return;
      }

      const blob = new Blob([response.data]);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `queue-export.${format}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      const { enqueueSnackbar } = await importWithRecovery(
        () => import("notistack"),
      );
      let message = null;
      // The request uses responseType:"blob", so an error body arrives as a Blob —
      // read and parse it to surface the server's actionable message instead of
      // a generic failure.
      try {
        const data = err?.response?.data;
        const parsed =
          data instanceof Blob ? JSON.parse(await data.text()) : data;
        message = parsed?.result || parsed?.message || null;
      } catch {
        // non-JSON / unreadable error body — keep the generic message
      }
      // The app's axios interceptor rejects with a flattened error
      // ({...body, statusCode}) and no `response`; a Blob body spreads to
      // nothing, so the status code is the only signal left for the size cap.
      const statusCode = err?.statusCode ?? err?.response?.status;
      if (!message) {
        message =
          statusCode === 413
            ? EXPORT_TOO_LARGE_MESSAGE
            : err?.message || "Export failed";
      }
      enqueueSnackbar(message, { variant: "error" });
    } finally {
      setExporting(null);
    }
  };

  return (
    <Box sx={{ p: 3, py: 0 }}>
      {/* Export */}
      <Stack
        direction="row"
        justifyContent="flex-end"
        spacing={1}
        sx={{ mb: 3 }}
      >
        <LoadingButton
          size="small"
          variant="outlined"
          loading={exporting === "json"}
          loadingPosition="start"
          disabled={Boolean(exporting)}
          startIcon={
            <Iconify icon="solar:download-minimalistic-linear" width={14} />
          }
          onClick={() => handleExport("json")}
        >
          {exporting === "json" ? "Exporting..." : "Export JSON"}
        </LoadingButton>
        <LoadingButton
          size="small"
          variant="outlined"
          loading={exporting === "csv"}
          loadingPosition="start"
          disabled={Boolean(exporting)}
          startIcon={
            <Iconify icon="solar:download-minimalistic-linear" width={14} />
          }
          onClick={() => handleExport("csv")}
        >
          {exporting === "csv" ? "Exporting..." : "Export CSV"}
        </LoadingButton>
      </Stack>

      <MetricStrip
        sx={{ mb: 3 }}
        items={[
          { label: "Total items", value: total || 0 },
          { label: "Completed", value: statusBreak.completed || 0 },
          { label: "Completion rate", value: `${completionPct}%` },
          { label: "Avg / day", value: tp.avg_per_day || tp.avgPerDay || 0 },
        ]}
      />

      {/* Status Bar */}
      <Box sx={{ mb: 3 }}>
        <StatusBar statusBreakdown={statusBreak} total={total} />
      </Box>

      {/* Daily Throughput */}
      {(tp.daily || []).length > 0 && (
        <Box sx={{ mb: 3 }}>
          <Typography variant="subtitle2" sx={{ mb: 1 }}>
            Daily Throughput (Last 30 Days)
          </Typography>
          <Stack
            direction="row"
            spacing={0.5}
            alignItems="flex-end"
            sx={{ height: 100, overflow: "hidden" }}
          >
            {(() => {
              const dailyData = tp.daily || [];
              const maxCount = dailyData.reduce(
                (max, x) => Math.max(max, x.count),
                1,
              );
              return dailyData.map((d, i) => {
                const height = (d.count / maxCount) * 100;
                return (
                  <Box
                    key={i}
                    sx={{
                      flex: 1,
                      maxWidth: 20,
                      height: `${height}%`,
                      bgcolor: "primary.main",
                      borderRadius: "4px 4px 0 0",
                      minHeight: 2,
                    }}
                    title={`${d.date}: ${d.count}`}
                  />
                );
              });
            })()}
          </Stack>
        </Box>
      )}

      {/* Label Distribution */}
      <Box sx={{ mb: 3 }}>
        <LabelDistribution
          labelDistribution={labelDist}
          reviewedRuns={reviewedRuns}
        />
      </Box>

      {/* Annotator Performance */}
      {annotatorPerf.length > 0 && (
        <Box>
          <Typography variant="subtitle2" sx={{ mb: 1 }}>
            Annotator Performance
          </Typography>
          <TableContainer>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Name</TableCell>
                  <TableCell
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                    align="right"
                  >
                    Completed
                  </TableCell>
                  <TableCell>Last Active</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {annotatorPerf.map((a) => (
                  <TableRow key={a.user_id}>
                    <TableCell>{a.name}</TableCell>
                    <TableCell
                      sx={{ fontVariantNumeric: "tabular-nums" }}
                      align="right"
                    >
                      {a.completed}
                    </TableCell>
                    <TableCell>
                      <Typography variant="caption" color="text.secondary">
                        {a.last_active ? fDateTime(a.last_active) : "—"}
                      </Typography>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        </Box>
      )}
    </Box>
  );
}

QueueAnalyticsTab.propTypes = {
  queueId: PropTypes.string.isRequired,
  /** The queue's `review`: what an experiment review queue is about. */
  review: PropTypes.object,
  /** Of this queue. */
  isManager: PropTypes.bool,
};
