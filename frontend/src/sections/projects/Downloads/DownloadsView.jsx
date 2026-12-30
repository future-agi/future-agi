import React, { useCallback, useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Paper,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  actionErrorMessage,
  errorStatus,
} from "src/sections/projects/requestErrors";
import axios, { endpoints } from "src/utils/axios";

const POLL_INTERVAL_MS = 5000;

const LIST_FAILED = "Could not load your exports. Try again in a moment.";
const PROJECT_NOT_FOUND =
  "This project does not exist, or you do not have access to it.";
const LINK_FAILED = "Could not get the download link. Try again in a moment.";
const EXPORT_NOT_FOUND =
  "This export is no longer available. Start a new export to download these rows.";
const FILE_UNAVAILABLE =
  "The file for this export has expired or is not available. Start a new export to download these rows.";
const EXPORT_FAILED =
  "The export could not be completed. Start a new export to try again.";

const ROW_TYPE_LABELS = {
  traces: "Traces",
  spans: "Spans",
  sessions: "Sessions",
};

const FORMAT_LABELS = {
  csv: "CSV",
  parquet: "Parquet",
};

const STATUS_META = {
  queued: { label: "Queued", color: "default" },
  running: { label: "Running", color: "info" },
  completed: { label: "Ready", color: "success" },
  failed: { label: "Failed", color: "error" },
};

const isActiveJob = (job) =>
  job?.status === "queued" || job?.status === "running";

function formatTimestamp(iso) {
  if (!iso) return "-";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "-";
  return date.toLocaleString();
}

function triggerDownload(url) {
  const link = document.createElement("a");
  link.href = url;
  link.rel = "noopener noreferrer";
  link.download = "";
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
}

export default function DownloadsView() {
  const { observeId } = useParams();
  const [jobs, setJobs] = useState([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [downloadingId, setDownloadingId] = useState(null);
  const [downloadError, setDownloadError] = useState("");
  const abortRef = useRef(null);

  const loadJobs = useCallback(
    async ({ background = false } = {}) => {
      if (!observeId) return;
      if (abortRef.current) {
        abortRef.current.abort();
      }
      const controller = new AbortController();
      abortRef.current = controller;

      if (background) {
        setRefreshing(true);
      } else {
        setLoading(true);
        setError("");
      }

      try {
        const res = await axios.get(endpoints.project.createBulkExport, {
          params: { project_id: observeId },
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        const list = Array.isArray(res?.data?.jobs) ? res.data.jobs : [];
        setJobs(list);
        setError("");
      } catch (err) {
        if (controller.signal.aborted || err?.name === "CanceledError") return;
        if (errorStatus(err) === 404) {
          setJobs([]);
          setError(PROJECT_NOT_FOUND);
          return;
        }
        setError(
          actionErrorMessage(err, {
            fallback: LIST_FAILED,
            retry: LIST_FAILED,
          }),
        );
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [observeId],
  );

  useEffect(() => {
    loadJobs();
    return () => {
      if (abortRef.current) {
        abortRef.current.abort();
      }
    };
  }, [loadJobs]);

  const hasActiveJobs = jobs.some(isActiveJob);

  useEffect(() => {
    if (!hasActiveJobs) return undefined;
    const timer = setInterval(() => {
      loadJobs({ background: true });
    }, POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [hasActiveJobs, loadJobs]);

  const handleDownload = useCallback(
    async (jobId) => {
      setDownloadingId(jobId);
      setDownloadError("");
      try {
        const res = await axios.get(endpoints.project.bulkExportStatus(jobId));
        const url = res?.data?.download_url;
        if (!url) {
          setDownloadError(res?.data?.error || FILE_UNAVAILABLE);
          return;
        }
        triggerDownload(url);
      } catch (err) {
        if (errorStatus(err) === 404) {
          setDownloadError(EXPORT_NOT_FOUND);
          // The list no longer has this export either.
          loadJobs({ background: true });
          return;
        }
        setDownloadError(
          actionErrorMessage(err, {
            fallback: LINK_FAILED,
            retry: LINK_FAILED,
          }),
        );
      } finally {
        setDownloadingId(null);
      }
    },
    [loadJobs],
  );

  return (
    <Box sx={{ p: 3, height: "100%", overflow: "auto" }}>
      <Stack spacing={2.5} sx={{ maxWidth: 1120, mx: "auto" }}>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={2}
        >
          <Box>
            <Typography variant="h6" color="text.primary">
              Downloads
            </Typography>
            <Typography variant="body2" color="text.secondary">
              Background exports you started for this project. You get an email
              when an export is ready or fails while running.
            </Typography>
          </Box>
          <Button
            variant="outlined"
            size="small"
            onClick={() => loadJobs({ background: true })}
            disabled={loading || refreshing}
            startIcon={
              refreshing ? (
                <CircularProgress size={14} color="inherit" />
              ) : (
                <Iconify icon="solar:refresh-linear" width={16} />
              )
            }
          >
            Refresh
          </Button>
        </Stack>

        {error && (
          <Alert
            severity="error"
            action={
              <Button color="inherit" size="small" onClick={() => loadJobs()}>
                Retry
              </Button>
            }
          >
            {error}
          </Alert>
        )}

        {downloadError && (
          <Alert severity="warning" onClose={() => setDownloadError("")}>
            {downloadError}
          </Alert>
        )}

        {loading ? (
          <Paper
            variant="outlined"
            sx={{
              p: 6,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
            }}
          >
            <Stack direction="row" spacing={1.5} alignItems="center">
              <CircularProgress size={20} />
              <Typography variant="body2" color="text.secondary">
                Loading exports...
              </Typography>
            </Stack>
          </Paper>
        ) : jobs.length === 0 && error ? null : jobs.length === 0 ? (
          <Paper variant="outlined" sx={{ p: 6, textAlign: "center" }}>
            <Stack spacing={1} alignItems="center">
              <Iconify
                icon="solar:download-minimalistic-linear"
                width={32}
                sx={{ color: "text.secondary" }}
              />
              <Typography variant="subtitle1" color="text.primary">
                No exports yet
              </Typography>
              <Typography variant="body2" color="text.secondary">
                Start a background export from the Trace, Spans, or Sessions
                toolbar to download filtered rows here.
              </Typography>
            </Stack>
          </Paper>
        ) : (
          <TableContainer component={Paper} variant="outlined">
            <Table size="small" aria-label="Project exports">
              <TableHead>
                <TableRow>
                  <TableCell>Type</TableCell>
                  <TableCell>Format</TableCell>
                  <TableCell>Status</TableCell>
                  <TableCell align="right">Rows</TableCell>
                  <TableCell>Started</TableCell>
                  <TableCell align="right">Action</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {jobs.map((job) => {
                  const meta = STATUS_META[job.status] || {
                    label: job.status || "Unknown",
                    color: "default",
                  };
                  const fmt = FORMAT_LABELS[job.format] || job.format || "CSV";
                  const fmtLabel =
                    job.compression === "gzip" ? `${fmt} (.gz)` : fmt;
                  return (
                    <TableRow key={job.id} hover>
                      <TableCell>
                        <Typography variant="body2" color="text.primary">
                          {ROW_TYPE_LABELS[job.row_type] || job.row_type}
                        </Typography>
                      </TableCell>
                      <TableCell>
                        <Typography variant="body2" color="text.secondary">
                          {fmtLabel}
                        </Typography>
                      </TableCell>
                      <TableCell>
                        <Stack spacing={0.5} alignItems="flex-start">
                          <Chip
                            size="small"
                            label={meta.label}
                            color={meta.color}
                            variant="outlined"
                          />
                          {job.status === "failed" && (
                            <Typography
                              variant="caption"
                              color="error.main"
                              sx={{ maxWidth: 320 }}
                            >
                              {job.error || EXPORT_FAILED}
                            </Typography>
                          )}
                        </Stack>
                      </TableCell>
                      <TableCell align="right">
                        <Typography variant="body2" color="text.primary">
                          {typeof job.row_count === "number"
                            ? job.row_count.toLocaleString()
                            : "-"}
                        </Typography>
                      </TableCell>
                      <TableCell>
                        <Typography variant="body2" color="text.secondary">
                          {formatTimestamp(job.created_at)}
                        </Typography>
                      </TableCell>
                      <TableCell align="right">
                        {job.status === "completed" ? (
                          <Button
                            size="small"
                            variant="outlined"
                            onClick={() => handleDownload(job.id)}
                            disabled={downloadingId === job.id}
                            startIcon={
                              downloadingId === job.id ? (
                                <CircularProgress size={14} color="inherit" />
                              ) : (
                                <Iconify
                                  icon="solar:download-minimalistic-linear"
                                  width={16}
                                />
                              )
                            }
                          >
                            Download
                          </Button>
                        ) : (
                          <Typography variant="caption" color="text.secondary">
                            {isActiveJob(job) ? "Preparing..." : "-"}
                          </Typography>
                        )}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </TableContainer>
        )}
      </Stack>
    </Box>
  );
}
