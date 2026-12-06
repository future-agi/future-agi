/* eslint-disable react/prop-types */
import EmptyState from "src/components/empty-state";
import React, { useState, useMemo, useCallback } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Box,
  Typography,
  Stack,
  Tab,
  Tabs,
  Grid,
  Chip,
  Button,
  Skeleton,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  InputAdornment,
  Slider,
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  IconButton,
  Collapse,
  LinearProgress,
  Alert,
  Tooltip,
  CircularProgress,
} from "@mui/material";
import Section from "src/components/section";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import SectionHeader from "../components/SectionHeader";
import { GATEWAY_ICONS } from "../constants/gatewayIcons";
import { enqueueSnackbar } from "notistack";
import { useGatewayHealthCheck } from "../hooks/useGatewayHealthCheck";
import {
  useGatewayConfig,
  useReloadConfig,
} from "../providers/hooks/useGatewayConfig";
import { useGatewayContext } from "../context/useGatewayContext";

import OrgConfigSection from "./OrgConfigSection";
import EmailAlertsCard from "./EmailAlertsCard";
import {
  useSubmitBatch,
  useBatchStatus,
  useCancelBatch,
} from "./hooks/useBatchJobs";
import { useBatchSubmissionOwner } from "./hooks/useBatchSubmissionOwner";
import {
  BATCH_DISCARD_HINT,
  BATCH_DISCARD_LABEL,
  BATCH_NEW_KEY_CONFIRM_MESSAGE,
  BATCH_OUTCOME_UNKNOWN_EXPIRED_MESSAGE,
  BATCH_OUTCOME_UNKNOWN_MESSAGE,
  isBatchKeyPastSafeRetry,
  isBatchOutcomeUnknown,
  isBatchSubmitErrorOutcomeUnknown,
} from "./hooks/batchSubmitOutcome";

// ---------------------------------------------------------------------------
// Gateway Settings Tab
// ---------------------------------------------------------------------------

const CHIP_ROLE = {
  success: "success",
  warning: "warning",
  error: "danger",
  info: "info",
  primary: "discovery",
  secondary: "discovery",
  default: "neutral",
};

const SettingsTab = ({ config, gateway }) => {
  const serverConfig = config?.server || {};
  const logging = config?.logging || {};
  const costTracking = config?.cost_tracking ?? config?.costTracking ?? {};

  return (
    <Stack spacing={2}>
      {/* Server config */}
      <Section variant="panel">
        <Typography variant="h6" mb={2}>
          Server Configuration
        </Typography>
        <Stack spacing={1}>
          <InfoLine label="Host" value={serverConfig.host || "\u2014"} />
          <InfoLine label="Port" value={serverConfig.port || "\u2014"} />
          <InfoLine
            label="Read Timeout"
            value={
              serverConfig.read_timeout ?? serverConfig.readTimeout ?? "\u2014"
            }
          />
          <InfoLine
            label="Write Timeout"
            value={
              serverConfig.write_timeout ??
              serverConfig.writeTimeout ??
              "\u2014"
            }
          />
          <InfoLine
            label="Idle Timeout"
            value={
              serverConfig.idle_timeout ?? serverConfig.idleTimeout ?? "\u2014"
            }
          />
          <InfoLine
            label="Shutdown Timeout"
            value={
              serverConfig.shutdown_timeout ??
              serverConfig.shutdownTimeout ??
              "\u2014"
            }
          />
        </Stack>
      </Section>

      {/* Gateway info */}
      <Section variant="panel">
        <Typography variant="h6" mb={2}>
          Gateway Info
        </Typography>
        <Stack spacing={1}>
          <InfoLine label="Name" value={gateway?.name || "\u2014"} />
          <InfoLine label="Base URL" value={gateway?.baseUrl || "\u2014"} />
          <InfoLine label="Status" value={gateway?.status || "\u2014"} />
          <InfoLine
            label="Providers"
            value={gateway?.providerCount ?? "\u2014"}
          />
          <InfoLine label="Models" value={gateway?.modelCount ?? "\u2014"} />
          <InfoLine
            label="Last Health Check"
            value={
              gateway?.lastHealthCheck
                ? new Date(gateway.lastHealthCheck).toLocaleString()
                : "Never"
            }
          />
        </Stack>
      </Section>

      {/* Logging */}
      <Section variant="panel">
        <Typography variant="h6" mb={2}>
          Logging
        </Typography>
        <Stack spacing={1}>
          <InfoLine label="Level" value={logging.level || "\u2014"} />
          <InfoLine label="Format" value={logging.format || "\u2014"} />
          <InfoLine
            label="Request Logging"
            value={logging.request_logging?.enabled ? "Enabled" : "Disabled"}
          />
          <InfoLine
            label="Include Bodies"
            value={logging.request_logging?.include_bodies ? "Yes" : "No"}
          />
        </Stack>
      </Section>

      {/* Cost Tracking */}
      <Section variant="panel">
        <Typography variant="h6" mb={2}>
          Cost Tracking
        </Typography>
        <InfoLine label="Enabled" value={costTracking.enabled ? "Yes" : "No"} />
      </Section>

      {/* Email Alerts */}
      <EmailAlertsCard />
    </Stack>
  );
};

// ---------------------------------------------------------------------------
// Full Config Tab
// ---------------------------------------------------------------------------

const FullConfigTab = ({ config }) => {
  const [search, setSearch] = useState("");
  const jsonStr = useMemo(
    () => JSON.stringify(config || {}, null, 2),
    [config],
  );

  const highlighted = useMemo(() => {
    if (!search.trim()) return null;
    const term = search.trim();
    const parts = jsonStr.split(
      new RegExp(`(${term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "gi"),
    );
    return parts.map((part, i) =>
      part.toLowerCase() === term.toLowerCase() ? (
        <Box
          key={i}
          component="span"
          sx={{
            bgcolor: "warning.light",
            color: "warning.contrastText",
            borderRadius: "4px",
            px: 0.25,
          }}
        >
          {part}
        </Box>
      ) : (
        part
      ),
    );
  }, [jsonStr, search]);

  const matchCount = useMemo(() => {
    if (!search.trim()) return 0;
    const term = search.trim().replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return (jsonStr.match(new RegExp(term, "gi")) || []).length;
  }, [jsonStr, search]);

  return (
    <Section variant="panel">
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        mb={2}
      >
        <Typography variant="h6">Full Gateway Configuration</Typography>
        <TextField
          size="small"
          placeholder="Search config..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          sx={{ width: 260 }}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify icon="solar:magnifier-linear" width={16} />
              </InputAdornment>
            ),
            endAdornment: search.trim() ? (
              <InputAdornment position="end">
                <Typography variant="caption" color="text.secondary">
                  {matchCount} match{matchCount !== 1 ? "es" : ""}
                </Typography>
              </InputAdornment>
            ) : null,
          }}
        />
      </Stack>
      <Box
        sx={{
          bgcolor: "action.hover",
          borderRadius: 1,
          p: 2,
          fontFamily: "monospace",
          fontSize: "0.75rem",
          whiteSpace: "pre-wrap",
          overflowX: "auto",
          maxHeight: 600,
        }}
      >
        {highlighted || jsonStr}
      </Box>
    </Section>
  );
};

// ---------------------------------------------------------------------------
// Batch Jobs Tab
// ---------------------------------------------------------------------------

const SAMPLE_REQUEST = {
  model: "gpt-4o-mini",
  messages: [{ role: "user", content: "Say hello in one sentence." }],
};

const BatchJobsTab = ({ config, gatewayId }) => {
  const batchConfig = config?.batch || config?.batch_api || {};
  const submitBatch = useSubmitBatch(gatewayId);
  const cancelBatch = useCancelBatch();
  // A submission kept from an earlier mount of this tab (a tab switch,
  // back/forward or a reload while an attempt may have been accepted): the
  // dialog resumes it in its Retry state, with its requests, concurrency and
  // key.
  const [restored] = useState(
    () => submitBatch.pendingSubmission?.() ?? null,
  );
  const [submitOpen, setSubmitOpen] = useState(false);
  const [requestsJson, setRequestsJson] = useState(() =>
    JSON.stringify(restored ? restored.requests : [SAMPLE_REQUEST], null, 2),
  );
  const [maxConcurrency, setMaxConcurrency] = useState(
    restored?.maxConcurrency ?? 5,
  );
  const [jsonError, setJsonError] = useState("");
  const [trackedJobs, setTrackedJobs] = useState([]);
  const [selectedJob, setSelectedJob] = useState(null);
  // Set once an attempt of the current submission had an unknown outcome, and
  // kept until a success or a discard: the dialog keeps its contents (read
  // only), and a retry resends the same Idempotency-Key.
  const [outcomeUnknown, setOutcomeUnknown] = useState(Boolean(restored));
  // Set when Retry was chosen after the key's safe-retry window: the next
  // click sends the requests under a new key.
  const [confirmNewKey, setConfirmNewKey] = useState(false);

  // Whether the current key is older than the window in which the gateway is
  // known to remember it.
  const keyPastSafeRetry = () => {
    const pending = submitBatch.pendingSubmission?.();
    return Boolean(pending) && isBatchKeyPastSafeRetry(pending.createdAt);
  };
  const retryExpired = outcomeUnknown && keyPastSafeRetry();

  // The dialog cannot be closed while a submission is in flight: its outcome
  // is not known yet. Once an attempt had an unknown outcome (the hook keeps
  // that with the key), closing keeps the key and the form, so reopening
  // resumes the same submission; otherwise closing ends the submission and the
  // next one gets a new key.
  const closeSubmitDialog = () => {
    if (submitBatch.isPending) return;
    setSubmitOpen(false);
    setConfirmNewKey(false);
    if (submitBatch.hasUnknownOutcome()) return;
    submitBatch.resetIdempotencyKey();
  };

  // Explicitly gives up a submission whose outcome is unknown: the next
  // submission gets a new key and starts from a fresh form.
  const discardSubmission = () => {
    if (submitBatch.isPending) return;
    setSubmitOpen(false);
    setOutcomeUnknown(false);
    setConfirmNewKey(false);
    submitBatch.resetIdempotencyKey();
    setRequestsJson(JSON.stringify([SAMPLE_REQUEST], null, 2));
    setMaxConcurrency(5);
    setJsonError("");
  };

  // A retry with the same key returns the same batch: track it once.
  const trackJob = (batchId, total) => {
    const submittedAt = new Date().toISOString();
    setTrackedJobs((prev) =>
      prev.some((job) => job.batch_id === batchId)
        ? prev
        : [{ batch_id: batchId, submittedAt, total }, ...prev],
    );
  };

  const handleJsonChange = useCallback((val) => {
    setRequestsJson(val);
    try {
      const parsed = JSON.parse(val);
      if (!Array.isArray(parsed)) {
        setJsonError("Must be a JSON array of request objects");
      } else if (parsed.length === 0) {
        setJsonError("At least one request is required");
      } else {
        setJsonError("");
      }
    } catch {
      setJsonError("Invalid JSON");
    }
  }, []);

  const handleSubmit = () => {
    // Every stored submission was removed under this dialog (a sign-out, or
    // an organization switch before its reload): the hook no longer has the
    // submission this Retry state shows, and its requests belong to the
    // previous session or organization. The hook would send them under a new
    // key, so nothing is sent here: the dialog stays open on a fresh, editable
    // form (the sample requests, concurrency 5).
    if (outcomeUnknown && !submitBatch.hasUnknownOutcome()) {
      setOutcomeUnknown(false);
      setConfirmNewKey(false);
      setRequestsJson(JSON.stringify([SAMPLE_REQUEST], null, 2));
      setMaxConcurrency(5);
      setJsonError("");
      return;
    }
    // Checked at click time: the dialog can stay open past the window. Past
    // it, a retry no longer counts as safe, and a new key is used only after
    // an explicit confirm.
    if (outcomeUnknown && !confirmNewKey && keyPastSafeRetry()) {
      setConfirmNewKey(true);
      return;
    }
    let requests;
    try {
      requests = JSON.parse(requestsJson);
    } catch {
      return;
    }
    if (confirmNewKey) {
      // Confirmed: a new submission with a new key. The old key and its
      // unknown outcome are dropped first, so a definite error on the new key
      // does not leave a Retry with no key behind it.
      submitBatch.resetIdempotencyKey();
      setOutcomeUnknown(false);
      setConfirmNewKey(false);
    }
    submitBatch.mutate(
      { gatewayId, requests, maxConcurrency },
      {
        onSuccess: (result) => {
          const batchId = result?.batch_id;
          if (batchId) trackJob(batchId, requests.length);
          if (isBatchOutcomeUnknown(result)) {
            setOutcomeUnknown(true);
            return;
          }
          setOutcomeUnknown(false);
          setSubmitOpen(false);
          setRequestsJson(JSON.stringify([SAMPLE_REQUEST], null, 2));
        },
        onError: (err) => {
          // A definite error after an unknown outcome does not clear it: the
          // earlier attempt may have been accepted.
          if (isBatchSubmitErrorOutcomeUnknown(err)) setOutcomeUnknown(true);
        },
      },
    );
  };

  const handleCancel = (batchId) => {
    cancelBatch.mutate({ gatewayId, batchId });
  };

  return (
    <Stack spacing={2}>
      {/* Batch API Config */}
      <Section variant="panel">
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          mb={2}
        >
          <Typography variant="h6">Batch API</Typography>
          <Button
            variant="contained"
            size="small"
            startIcon={<Iconify icon="solar:add-linear" width={20} />}
            onClick={() => setSubmitOpen(true)}
          >
            Submit Batch Job
          </Button>
        </Stack>
        {Object.keys(batchConfig).length > 0 ? (
          <Stack spacing={1}>
            <InfoLine
              label="Enabled"
              value={batchConfig.enabled ? "Yes" : "No"}
            />
            <InfoLine
              label="Max Concurrent"
              value={
                batchConfig.max_concurrent ??
                batchConfig.maxConcurrent ??
                "\u2014"
              }
            />
            <InfoLine
              label="Storage"
              value={
                batchConfig.storage_path ?? batchConfig.storagePath ?? "\u2014"
              }
            />
          </Stack>
        ) : (
          <Typography variant="body2" color="text.secondary">
            Batch API configuration not found in gateway config. Jobs can still
            be submitted directly.
          </Typography>
        )}
      </Section>

      {/* Tracked Jobs */}
      <Section variant="panel">
        <Typography variant="h6" mb={2}>
          Batch Jobs
        </Typography>
        {trackedJobs.length === 0 ? (
          <EmptyState
            icon="solar:upload-minimalistic-linear"
            title="No batch jobs yet"
            description="Submitted batch jobs will appear here."
            action={
              <Button
                variant="contained"
                color="primary"
                size="small"
                onClick={() => setSubmitOpen(true)}
              >
                Submit batch job
              </Button>
            }
            sx={{ pt: 6, pb: 6 }}
          />
        ) : (
          <TableContainer>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Batch ID</TableCell>
                  <TableCell>Requests</TableCell>
                  <TableCell>Status</TableCell>
                  <TableCell>Submitted</TableCell>
                  <TableCell
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                    align="right"
                  >
                    Actions
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {trackedJobs.map((job) => (
                  <BatchJobRow
                    key={job.batch_id}
                    job={job}
                    gatewayId={gatewayId}
                    onCancel={handleCancel}
                    onViewDetails={setSelectedJob}
                  />
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        )}
      </Section>

      {/* Submit Dialog */}
      <Dialog
        open={submitOpen}
        onClose={closeSubmitDialog}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 960 } }}
        fullWidth
      >
        <DialogTitle>Submit Batch Job</DialogTitle>
        <DialogContent dividers>
          <Stack spacing={2.5} sx={{ pt: 1 }}>
            {outcomeUnknown && (
              <Alert
                severity={retryExpired ? "warning" : "info"}
                variant="outlined"
              >
                <Typography variant="body2">
                  {retryExpired
                    ? BATCH_OUTCOME_UNKNOWN_EXPIRED_MESSAGE
                    : BATCH_OUTCOME_UNKNOWN_MESSAGE}
                </Typography>
                <Typography variant="body2" mt={1}>
                  {BATCH_DISCARD_HINT}
                </Typography>
              </Alert>
            )}
            {confirmNewKey && (
              <Alert severity="warning" variant="outlined">
                {BATCH_NEW_KEY_CONFIRM_MESSAGE}
              </Alert>
            )}
            <Box>
              <Typography variant="subtitle2" mb={1}>
                Requests (JSON array of chat completion request objects)
              </Typography>
              {/* After an unknown outcome a retry must send the same requests
                  and concurrency (other requests under the key are refused):
                  editing needs a Discard. */}
              <TextField
                multiline
                minRows={8}
                maxRows={20}
                fullWidth
                value={requestsJson}
                onChange={(e) => handleJsonChange(e.target.value)}
                InputProps={{ readOnly: outcomeUnknown }}
                error={Boolean(jsonError)}
                helperText={
                  jsonError ||
                  (outcomeUnknown
                    ? "Discard this submission to edit the requests"
                    : "Each object should have model and messages fields")
                }
                sx={{
                  "& .MuiInputBase-input": {
                    fontFamily: "monospace",
                    fontSize: "12px",
                  },
                }}
              />
            </Box>
            <Box>
              <Typography variant="subtitle2" mb={1}>
                Max Concurrency: {maxConcurrency}
              </Typography>
              <Slider
                value={maxConcurrency}
                onChange={(_, v) => setMaxConcurrency(v)}
                disabled={outcomeUnknown}
                min={1}
                max={50}
                marks={[
                  { value: 1, label: "1" },
                  { value: 10, label: "10" },
                  { value: 25, label: "25" },
                  { value: 50, label: "50" },
                ]}
                valueLabelDisplay="auto"
                sx={{ maxWidth: 400 }}
              />
            </Box>
            <Alert severity="info" variant="outlined">
              Each request is sent through the gateway pipeline (routing,
              guardrails, caching) independently. Results include per-request
              cost and token usage.
            </Alert>
          </Stack>
        </DialogContent>
        <DialogActions sx={{ px: 3, py: 2 }}>
          {outcomeUnknown && (
            <Button
              color="error"
              onClick={discardSubmission}
              disabled={submitBatch.isPending}
            >
              {BATCH_DISCARD_LABEL}
            </Button>
          )}
          <Button onClick={closeSubmitDialog} disabled={submitBatch.isPending}>
            Cancel
          </Button>
          <Button
            variant="contained"
            onClick={handleSubmit}
            disabled={submitBatch.isPending || Boolean(jsonError)}
            startIcon={
              submitBatch.isPending ? <CircularProgress size={16} /> : null
            }
          >
            {submitBatch.isPending
              ? "Submitting..."
              : confirmNewKey
                ? "Submit as a new batch"
                : outcomeUnknown
                  ? "Retry"
                  : "Submit"}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Batch Detail Dialog */}
      {selectedJob && (
        <BatchDetailDialog
          gatewayId={gatewayId}
          batchId={selectedJob}
          onClose={() => setSelectedJob(null)}
        />
      )}
    </Stack>
  );
};

// ---------------------------------------------------------------------------
// Batch Job Row — auto-polls status
// ---------------------------------------------------------------------------

const BatchJobRow = ({ job, gatewayId, onCancel, onViewDetails }) => {
  const { data: status } = useBatchStatus(gatewayId, job.batch_id);

  const batchStatus = status?.status || "pending";
  const completed =
    (status?.summary?.completed ?? 0) + (status?.summary?.failed ?? 0);
  const total = status?.total ?? job.total;
  const progress = total > 0 ? (completed / total) * 100 : 0;

  return (
    <TableRow>
      <TableCell>
        <Typography variant="body2" fontFamily="monospace" fontSize="0.75rem">
          {job.batch_id.substring(0, 12)}...
        </Typography>
      </TableCell>
      <TableCell>{total}</TableCell>
      <TableCell>
        <Stack spacing={0.5}>
          <StatusBadge status={batchStatus} />
          {batchStatus === "processing" && (
            <LinearProgress
              variant="determinate"
              value={progress}
              sx={{ height: 4, borderRadius: 2, width: 80 }}
            />
          )}
        </Stack>
      </TableCell>
      <TableCell>
        <Typography variant="caption">
          {new Date(job.submittedAt).toLocaleTimeString()}
        </Typography>
      </TableCell>
      <TableCell sx={{ fontVariantNumeric: "tabular-nums" }} align="right">
        <Stack direction="row" spacing={0.5} justifyContent="flex-end">
          <Tooltip title="View Details">
            <IconButton
              className="row-hover-action"
              size="small"
              onClick={() => onViewDetails(job.batch_id)}
            >
              <Iconify icon="solar:eye-linear" width={20} />
            </IconButton>
          </Tooltip>
          {(batchStatus === "pending" || batchStatus === "processing") && (
            <Tooltip title="Cancel">
              <IconButton
                className="row-hover-action"
                size="small"
                color="error"
                onClick={() => onCancel(job.batch_id)}
              >
                <Iconify icon="solar:close-circle-linear" width={20} />
              </IconButton>
            </Tooltip>
          )}
        </Stack>
      </TableCell>
    </TableRow>
  );
};

// ---------------------------------------------------------------------------
// Batch Detail Dialog — shows results once complete
// ---------------------------------------------------------------------------

const BatchDetailDialog = ({ gatewayId, batchId, onClose }) => {
  const { data: batch, isLoading } = useBatchStatus(gatewayId, batchId);
  const [expandedIdx, setExpandedIdx] = useState(null);

  const summary = batch?.summary;
  const results = batch?.results || [];
  const isTerminal =
    batch?.status === "completed" || batch?.status === "cancelled";

  return (
    <Dialog
      open
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 960 } }}
      fullWidth
    >
      <DialogTitle>
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
        >
          <Stack direction="row" alignItems="center" spacing={1}>
            <Typography variant="h6">Batch Details</Typography>
            <Chip
              label={batch?.status || "loading"}
              size="small"
              color={
                batch?.status === "completed"
                  ? "success"
                  : batch?.status === "cancelled"
                    ? "warning"
                    : "info"
              }
              variant="outlined"
            />
          </Stack>
          <IconButton onClick={onClose} size="small">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>
      </DialogTitle>
      <DialogContent dividers>
        {isLoading ? (
          <Stack spacing={2} sx={{ py: 3 }}>
            <Skeleton variant="rounded" height={60} />
            <Skeleton variant="rounded" height={200} />
          </Stack>
        ) : (
          <Stack spacing={2}>
            {/* Summary stats */}
            <Grid container spacing={2}>
              <Grid item xs={6} sm={2}>
                <StatBox label="Total" value={batch?.total ?? 0} />
              </Grid>
              <Grid item xs={6} sm={2}>
                <StatBox label="Completed" value={summary?.completed ?? 0} />
              </Grid>
              <Grid item xs={6} sm={2}>
                <StatBox label="Failed" value={summary?.failed ?? 0} />
              </Grid>
              <Grid item xs={6} sm={2}>
                <StatBox label="Cancelled" value={summary?.cancelled ?? 0} />
              </Grid>
              <Grid item xs={6} sm={2}>
                <StatBox
                  label="Total Cost"
                  value={
                    summary?.total_cost != null
                      ? `$${Number(summary.total_cost).toFixed(4)}`
                      : "\u2014"
                  }
                />
              </Grid>
              <Grid item xs={6} sm={2}>
                <StatBox
                  label="Tokens"
                  value={
                    (summary?.total_input_tokens ?? 0) +
                    (summary?.total_output_tokens ?? 0)
                  }
                />
              </Grid>
            </Grid>

            {!isTerminal && (
              <LinearProgress
                sx={{ borderRadius: 2 }}
                variant={batch?.total > 0 ? "determinate" : "indeterminate"}
                value={
                  batch?.total > 0
                    ? (((summary?.completed ?? 0) + (summary?.failed ?? 0)) /
                        batch.total) *
                      100
                    : 0
                }
              />
            )}

            {/* Results table */}
            {results.length > 0 && (
              <TableContainer>
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell width={40}>#</TableCell>
                      <TableCell>Status</TableCell>
                      <TableCell>Cost</TableCell>
                      <TableCell>Input Tokens</TableCell>
                      <TableCell>Output Tokens</TableCell>
                      <TableCell>Response Preview</TableCell>
                      <TableCell width={40} />
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {results.map((r) => (
                      <React.Fragment key={r.index}>
                        <TableRow
                          hover
                          sx={{ cursor: "pointer" }}
                          onClick={() =>
                            setExpandedIdx(
                              expandedIdx === r.index ? null : r.index,
                            )
                          }
                        >
                          <TableCell>{r.index}</TableCell>
                          <TableCell>
                            <StatusBadge
                              status={r.status}
                              label={String(r.status)}
                              role={
                                CHIP_ROLE[
                                  r.status === "success"
                                    ? "success"
                                    : r.status === "error"
                                      ? "error"
                                      : "default"
                                ]
                              }
                            />
                          </TableCell>
                          <TableCell
                            sx={{ fontVariantNumeric: "tabular-nums" }}
                          >
                            {r.cost != null
                              ? `$${Number(r.cost).toFixed(4)}`
                              : "\u2014"}
                          </TableCell>
                          <TableCell>{r.input_tokens ?? "\u2014"}</TableCell>
                          <TableCell>{r.output_tokens ?? "\u2014"}</TableCell>
                          <TableCell>
                            <Typography
                              variant="caption"
                              noWrap
                              sx={{ maxWidth: 300, display: "block" }}
                            >
                              {r.error ||
                                r.response?.choices?.[0]?.message?.content?.substring(
                                  0,
                                  100,
                                ) ||
                                "\u2014"}
                            </Typography>
                          </TableCell>
                          <TableCell>
                            <Iconify
                              icon={
                                expandedIdx === r.index
                                  ? "solar:alt-arrow-up-linear"
                                  : "solar:alt-arrow-down-linear"
                              }
                              width={20}
                            />
                          </TableCell>
                        </TableRow>
                        <TableRow>
                          <TableCell colSpan={7} sx={{ py: 0, border: 0 }}>
                            <Collapse in={expandedIdx === r.index}>
                              <Box
                                sx={{
                                  bgcolor: "action.hover",
                                  borderRadius: 1,
                                  p: 2,
                                  my: 1,
                                  fontFamily: "monospace",
                                  fontSize: "12px",
                                  whiteSpace: "pre-wrap",
                                  maxHeight: 300,
                                  overflow: "auto",
                                }}
                              >
                                {JSON.stringify(
                                  r.error
                                    ? { error: r.error }
                                    : r.response || {},
                                  null,
                                  2,
                                )}
                              </Box>
                            </Collapse>
                          </TableCell>
                        </TableRow>
                      </React.Fragment>
                    ))}
                  </TableBody>
                </Table>
              </TableContainer>
            )}

            {isTerminal && results.length === 0 && (
              <Typography
                variant="body2"
                color="text.secondary"
                textAlign="center"
                py={2}
              >
                No results available.
              </Typography>
            )}
          </Stack>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Close</Button>
      </DialogActions>
    </Dialog>
  );
};

const StatBox = ({ label, value }) => (
  <Box textAlign="center">
    <Typography variant="caption" color="text.secondary">
      {label}
    </Typography>
    <Typography variant="h6" fontWeight={600}>
      {String(value)}
    </Typography>
  </Box>
);

const TAB_SLUGS = ["settings", "org-config", "batch-jobs", "full-config"];

function tabSlugToIndex(slug) {
  const idx = TAB_SLUGS.indexOf(slug);
  return idx >= 0 ? idx : 0;
}

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------

const GatewaySettingsSection = () => {
  const { tab: tabSlug } = useParams();
  const navigate = useNavigate();
  const tab = tabSlugToIndex(tabSlug);

  const handleTabChange = useCallback(
    (_, newIndex) => {
      if (newIndex === 0) {
        navigate("/dashboard/gateway/settings", { replace: true });
      } else {
        navigate(`/dashboard/gateway/settings/${TAB_SLUGS[newIndex]}`, {
          replace: true,
        });
      }
    },
    [navigate],
  );

  const { gateway, gatewayId, isLoading: gwLoading } = useGatewayContext();
  const batchOwner = useBatchSubmissionOwner();

  const { data: config, isLoading: configLoading } =
    useGatewayConfig(gatewayId);
  const reloadMutation = useReloadConfig();

  const healthCheckMutation = useGatewayHealthCheck();

  const handleReloadConfig = useCallback(() => {
    reloadMutation.mutate(gatewayId, {
      onSuccess: () => {
        enqueueSnackbar("Configuration reloaded", { variant: "success" });
      },
      onError: () => {
        enqueueSnackbar("Failed to reload config", { variant: "error" });
      },
    });
  }, [gatewayId, reloadMutation]);

  if (gwLoading || configLoading) {
    return (
      <Box p={3}>
        <Stack direction="row" justifyContent="space-between" mb={3}>
          <Skeleton width={220} height={40} />
          <Stack direction="row" spacing={1}>
            <Skeleton width={100} height={36} variant="rounded" />
            <Skeleton width={120} height={36} variant="rounded" />
            <Skeleton width={100} height={36} variant="rounded" />
          </Stack>
        </Stack>
        <Skeleton width="40%" height={40} sx={{ mb: 3 }} />
        <Stack spacing={2}>
          <Skeleton variant="rounded" width="100%" height={180} />
          <Skeleton variant="rounded" width="100%" height={180} />
          <Skeleton variant="rounded" width="100%" height={100} />
        </Stack>
      </Box>
    );
  }

  return (
    <Box p={3}>
      <SectionHeader
        icon={GATEWAY_ICONS.settings}
        title="Settings"
        subtitle="Gateway configuration, health checks, and administration"
        actions={[
          {
            label: healthCheckMutation.isPending
              ? "Checking..."
              : "Health Check",
            variant: "outlined",
            size: "small",
            onClick: () => healthCheckMutation.mutate(gatewayId),
            disabled: healthCheckMutation.isPending,
          },
          {
            label: reloadMutation.isPending ? "Reloading..." : "Reload Config",
            variant: "outlined",
            size: "small",
            icon: "solar:refresh-linear",
            onClick: handleReloadConfig,
            disabled: reloadMutation.isPending,
          },
        ]}
      />

      <Tabs
        value={tab}
        onChange={handleTabChange}
        sx={{
          boxShadow: "none",
          mb: 3,
          borderBottom: 1,
          borderColor: "divider",
        }}
      >
        <Tab label="Settings" />
        <Tab label="Org Config" />
        <Tab label="Batch Jobs" />
        <Tab label="Full Config (Read-Only)" />
      </Tabs>

      {tab === 0 && <SettingsTab config={config} gateway={gateway} />}
      {tab === 1 && <OrgConfigSection />}
      {/* Keyed by organization, user and gateway: the tab's form and Retry
          state belong to one submission of one gateway for one organization
          and user, so another gateway, organization or account starts from
          its own. */}
      {tab === 2 && (
        <BatchJobsTab
          key={JSON.stringify([
            batchOwner.organizationId,
            batchOwner.userId,
            gatewayId,
          ])}
          config={config}
          gatewayId={gatewayId}
        />
      )}
      {tab === 3 && <FullConfigTab config={config} />}
    </Box>
  );
};

const InfoLine = ({ label, value }) => (
  <Stack direction="row" spacing={2}>
    <Typography
      variant="body2"
      color="text.secondary"
      sx={{ minWidth: 150, flexShrink: 0 }}
    >
      {label}
    </Typography>
    <Typography variant="body2" sx={{ wordBreak: "break-all" }}>
      {String(value)}
    </Typography>
  </Stack>
);

export default GatewaySettingsSection;
