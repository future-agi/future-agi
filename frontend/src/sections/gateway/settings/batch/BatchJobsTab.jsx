import { formatExactMoney } from "src/sections/common/format/money";
/* eslint-disable react/prop-types */
// Settings > Batch jobs: submit a batch of chat completions through the
// gateway as the organization, follow each job and read its results. The
// Batch API card states what the gateway reports about its batch runner
// (GET /-/config batch block). Submitting and cancelling a batch spend the
// organization's credits on its providers, so only an Owner or Admin can;
// reading stays open.
import React, { useCallback, useEffect, useId, useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Collapse,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  LinearProgress,
  Menu,
  MenuItem,
  Skeleton,
  Slider,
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
import { enqueueSnackbar } from "notistack";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip";
import StatusBadge from "src/components/status-badge";
import { ROW_HEIGHT } from "src/theme/sizes";
import SettingsPanel from "../ui/SettingsPanel";
import KeyValueList from "../ui/KeyValueList";
import { useOrganization } from "src/contexts/OrganizationContext";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import ConfirmDialog from "../../components/ConfirmDialog";
import EventTime from "../../components/EventTime";
import GatewayEmptyState from "../../components/GatewayEmptyState";
import StackedRowCards, {
  cardMenuAnchor,
} from "../../components/StackedRowCards";
import useCardLayout from "../../components/useCardLayout";
import { batchChargeKnown, batchTotalKnown } from "./batchCharge";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import {
  useSubmitBatch,
  useBatchStatus,
  useCancelBatch,
} from "../hooks/useBatchJobs";
import {
  NOT_REPORTED,
  batchPipelineNote,
  formatBytes,
  formatKeptFor,
  isBlock,
} from "../gatewayReport";
import { GATEWAY_MONO } from "../../utils/fonts";
import { FIELD_LABEL_OFFSET } from "../../components/frame/fieldRow";
import CopyButton from "../ui/CopyButton";
import { ALL_FAILED, batchEndReason, batchStorageText } from "./batchEnd";
import { batchResultsExport } from "./batchResultsExport";

const NotReported = ({ what }) => (
  <Typography variant="body2" color="text.secondary">
    This gateway did not report its {what} settings.
  </Typography>
);

// What a batch job is, said where the tab opens.
const BATCH_INTRO =
  "A batch job runs a list of chat completion requests through the gateway in one submission, as your organization; follow and export results here.";
// When console batch submission is not available (delegated_batch_available
// is false). Submit stays hidden and an existing job can still be opened and
// cancelled while the gateway's reported batch settings remain visible.
const BATCH_SUBMIT_OFF =
  "Batch submission from the console is not available yet.";

// The list below holds this browser tab's own submissions, so an empty one says
// nothing about the batches the organization sent to /v1/batches. Those have no
// recorded person, and the API opens such a batch for an Owner or Admin only.
const apiJobsNote = (isAdmin) =>
  isAdmin
    ? "Batches sent with the API are not listed here; open one by its ID above."
    : "Batches sent with the API are not listed here; an Owner or Admin can open one by its ID.";

const SAMPLE_REQUEST = {
  model: "gpt-5-mini",
  messages: [{ role: "user", content: "Say hello in one sentence." }],
};

// There is no list-jobs API. Jobs submitted here are kept for this browser
// tab, per organization and gateway (every org's gateway id is "default"),
// so switching settings tabs or reloading does not lose them. Without a known
// organization the list stays in this view only.
const trackedJobsKey = (orgId, gatewayId) =>
  orgId && gatewayId
    ? `gateway-batch-jobs:${JSON.stringify([orgId, gatewayId])}`
    : null;

const readTrackedJobs = (key) => {
  if (!key) return [];
  try {
    const stored = JSON.parse(window.sessionStorage.getItem(key) || "[]");
    return Array.isArray(stored)
      ? stored.filter(
          (job) => typeof job?.batch_id === "string" && job.batch_id !== "",
        )
      : [];
  } catch {
    return [];
  }
};

const writeTrackedJobs = (key, jobs) => {
  if (!key) return;
  try {
    window.sessionStorage.setItem(key, JSON.stringify(jobs));
  } catch {
    // Storage is unavailable or full: the list stays in this view.
  }
};

// Submission history and pending dialogs belong only to this org/gateway.
const BatchJobsTab = (props) => {
  const { currentOrganizationId } = useOrganization();
  const orgId = currentOrganizationId || null;
  return (
    <BatchJobsView
      key={JSON.stringify([orgId, props.gatewayId ?? null])}
      storageKey={trackedJobsKey(orgId, props.gatewayId)}
      {...props}
    />
  );
};

const BatchJobsView = ({
  config,
  configLoading,
  configError,
  onRetryConfig,
  gatewayId,
  storageKey,
  submissionAvailable = true,
}) => {
  const submitOffId = useId();
  const concurrencyId = useId();
  // Below 640 px the jobs list is stacked cards (shell contract section 5).
  const stacked = useCardLayout();
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const selectedJob = searchParams.get("batch_id") || null;
  const [jobIdInput, setJobIdInput] = useState("");

  const openJob = (batchId) => {
    const next = new URLSearchParams(location.search);
    next.set("tab", "batch-jobs");
    next.set("batch_id", batchId);
    navigate(
      { pathname: location.pathname, search: `?${next}`, hash: location.hash },
      {
        state: {
          ...location.state,
          batchRecovery: { gatewayId, batchId },
        },
      },
    );
  };

  const closeJob = () => {
    // Locally opened details have a prior entry (including its selection).
    // A pasted link has no such entry; clear only batch_id in place instead.
    const opened = location.state?.batchRecovery;
    if (opened?.gatewayId === gatewayId && opened?.batchId === selectedJob) {
      navigate(-1);
      return;
    }
    const next = new URLSearchParams(location.search);
    next.delete("batch_id");
    const state = { ...location.state };
    delete state.batchRecovery;
    navigate(
      { pathname: location.pathname, search: `?${next}`, hash: location.hash },
      { replace: true, state },
    );
  };

  // The gateway's batch facts (GET /-/config batch block).
  const batchConfig = isBlock(config?.batch) ? config.batch : null;
  const [submitOpen, setSubmitOpen] = useState(false);
  const [requestsJson, setRequestsJson] = useState(
    JSON.stringify([SAMPLE_REQUEST], null, 2),
  );
  const [maxConcurrency, setMaxConcurrency] = useState(5);
  const [jsonError, setJsonError] = useState("");
  const [trackedJobs, setTrackedJobs] = useState(() =>
    readTrackedJobs(storageKey),
  );
  const [cancelTarget, setCancelTarget] = useState(null);
  // Keep the target copy visible until the closing dialog has exited.

  const submitBatch = useSubmitBatch();
  const cancelBatch = useCancelBatch();
  // Submitting or cancelling a batch spends the org's credits on its
  // providers: Owner or Admin only (useGatewayAdmin). Reading stays open.
  const { canEdit } = useGatewayAdmin();

  useEffect(() => {
    writeTrackedJobs(storageKey, trackedJobs);
  }, [storageKey, trackedJobs]);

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
    let requests;
    try {
      requests = JSON.parse(requestsJson);
    } catch {
      return;
    }
    submitBatch.mutate(
      { gatewayId, requests, maxConcurrency },
      {
        onSuccess: (result) => {
          const batchId = result?.batch_id;
          if (batchId) {
            setTrackedJobs((prev) => [
              {
                batch_id: batchId,
                submittedAt: new Date().toISOString(),
                total: requests.length,
              },
              ...prev.filter((job) => job.batch_id !== batchId),
            ]);
          }
          setSubmitOpen(false);
          setRequestsJson(JSON.stringify([SAMPLE_REQUEST], null, 2));
        },
      },
    );
  };

  const requestCancel = (batchId) => {
    if (!canEdit || !gatewayId || cancelBatch.isPending) return;
    setCancelTarget(batchId);
  };
  const handleCancel = (batchId) => {
    if (!canEdit || !gatewayId || !batchId || cancelBatch.isPending) return;
    cancelBatch.mutate({ gatewayId, batchId });
  };

  return (
    <Stack spacing={2}>
      {/* Batch API Config */}
      <SettingsPanel
        title="Batch API"
        description={BATCH_INTRO}
        actions={
          trackedJobs.length > 0 ? (
            <GatewayAdminOnly allowed={canEdit}>
              <Button
                variant="contained"
                color="primary"
                startIcon={
                  <Iconify icon="solar:add-circle-linear" width={14} />
                }
                onClick={() => setSubmitOpen(true)}
                disabled={!canEdit || !submissionAvailable}
                aria-describedby={submissionAvailable ? undefined : submitOffId}
              >
                Submit batch job
              </Button>
            </GatewayAdminOnly>
          ) : null
        }
      >
        {!submissionAvailable && (
          <Alert severity="info">
            <span id={submitOffId}>{BATCH_SUBMIT_OFF}</span>
          </Alert>
        )}
        {configLoading ? (
          <Stack spacing={1} role="status" aria-label="Loading batch settings">
            <Skeleton variant="text" width="60%" />
            <Skeleton variant="text" width="45%" />
            <Skeleton variant="text" width="30%" />
          </Stack>
        ) : configError ? (
          <Alert
            severity="warning"
            action={
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                onClick={() => onRetryConfig?.()}
              >
                Try again
              </Button>
            }
          >
            Batch settings are unavailable. You can still open a job by ID.
          </Alert>
        ) : batchConfig ? (
          <KeyValueList
            rows={[
              {
                label: "Storage",
                value: batchStorageText(batchConfig.storage),
              },
              {
                label: "Results kept",
                value:
                  typeof batchConfig.result_retention_s === "number"
                    ? `At least ${formatKeptFor(batchConfig.result_retention_s)} after a batch ends`
                    : NOT_REPORTED,
              },
              {
                label: "Concurrency",
                value:
                  typeof batchConfig.default_max_concurrency === "number"
                    ? `Set per submission (${batchConfig.default_max_concurrency} when a submission sets none)`
                    : "Set per submission",
              },
              {
                label: "Largest submission",
                value: String(formatBytes(batchConfig.max_body_bytes)),
              },
            ]}
          />
        ) : (
          <NotReported what="batch" />
        )}
      </SettingsPanel>

      <SettingsPanel
        title="Open job by ID"
        description="Reopen a job you are authorized to read, without submitting it again."
      >
        <Stack
          component="form"
          direction={{ xs: "column", sm: "row" }}
          spacing={1}
          // On a row (sm up) the button lines up with the field's box.
          sx={{
            alignItems: { sm: "center" },
            [`& > :not(.MuiFormControl-root)`]: {
              mt: { sm: FIELD_LABEL_OFFSET },
            },
          }}
          onSubmit={(event) => {
            event.preventDefault();
            if (gatewayId && jobIdInput.trim()) openJob(jobIdInput.trim());
          }}
        >
          <TextField
            label="Batch job ID"
            value={jobIdInput}
            onChange={(event) => setJobIdInput(event.target.value)}
            size="small"
            fullWidth
          />
          <Button
            type="submit"
            variant="outlined"
            disabled={!gatewayId || !jobIdInput.trim()}
            sx={{ flexShrink: 0 }}
          >
            Open job
          </Button>
        </Stack>
      </SettingsPanel>

      {/* Jobs submitted in this browser tab, not an all-jobs API. */}
      <SettingsPanel
        title="Jobs submitted in this view"
        description="This list keeps jobs submitted in this browser tab. Copy a job's reference or link to reopen it later."
      >
        {trackedJobs.length === 0 ? (
          <GatewayEmptyState
            icon="inbox"
            title="No jobs submitted in this browser tab"
            description={
              !submissionAvailable
                ? `${BATCH_SUBMIT_OFF} ${apiJobsNote(canEdit)}`
                : canEdit
                  ? `Submit a batch job to follow it here. ${apiJobsNote(true)}`
                  : `An Owner or Admin can submit one. ${apiJobsNote(false)}`
            }
            actionLabel={
              canEdit && submissionAvailable ? "Submit batch job" : undefined
            }
            onAction={
              canEdit && submissionAvailable
                ? () => setSubmitOpen(true)
                : undefined
            }
          />
        ) : stacked ? (
          <StackedRowCards
            aria-label="Batch jobs"
            rows={trackedJobs}
            getId={(job) => job.batch_id}
            onOpen={(job) => openJob(job.batch_id)}
            renderTitle={(job) => (
              <>
                Submitted <SubmittedAt value={job.submittedAt} />
              </>
            )}
            renderMeta={(job) => [
              <BatchJobRequests
                key="requests"
                job={job}
                gatewayId={gatewayId}
              />,
              <BatchJobChecked key="checked" job={job} gatewayId={gatewayId} />,
            ]}
            renderStatus={(job) => (
              <BatchJobStatusPill job={job} gatewayId={gatewayId} />
            )}
            renderAction={(job) => (
              <BatchJobCardActions
                job={job}
                gatewayId={gatewayId}
                onCancel={requestCancel}
                canCancel={canEdit}
                onViewDetails={openJob}
              />
            )}
          />
        ) : (
          <TableContainer>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Batch job</TableCell>
                  <TableCell>Status</TableCell>
                  <TableCell align="right">Actions</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {trackedJobs.map((job) => (
                  <BatchJobRow
                    key={job.batch_id}
                    job={job}
                    gatewayId={gatewayId}
                    onCancel={requestCancel}
                    canCancel={canEdit}
                    onViewDetails={openJob}
                  />
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        )}
      </SettingsPanel>

      {/* Submit Dialog */}
      <ClosableDialog
        open={submitOpen}
        onClose={() => setSubmitOpen(false)}
        maxWidth="md"
        fullWidth
      >
        <DialogTitle>Submit batch job</DialogTitle>
        <DialogContent dividers>
          <Stack spacing={2.5} sx={{ pt: 1 }}>
            <Box>
              <TextField
                label="Requests"
                size="small"
                multiline
                minRows={8}
                maxRows={20}
                fullWidth
                value={requestsJson}
                onChange={(e) => handleJsonChange(e.target.value)}
                error={Boolean(jsonError)}
                helperText={
                  jsonError ||
                  "A JSON array of chat completion requests, each with model and messages"
                }
                sx={{
                  "& .MuiInputBase-input": {
                    typography: "code_md",
                    fontFamily: GATEWAY_MONO,
                  },
                }}
              />
            </Box>
            <Box>
              <Typography id={concurrencyId} typography="m3" mb={1}>
                Max concurrency: {maxConcurrency}
              </Typography>
              <Slider
                aria-labelledby={concurrencyId}
                value={maxConcurrency}
                onChange={(_, v) => setMaxConcurrency(v)}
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
              {batchPipelineNote(config)}
            </Alert>
          </Stack>
        </DialogContent>
        <DialogActions sx={{ px: 3, py: 2 }}>
          <Button onClick={() => setSubmitOpen(false)}>Cancel</Button>
          <Button
            variant="contained"
            color="primary"
            onClick={handleSubmit}
            disabled={submitBatch.isPending || Boolean(jsonError)}
            startIcon={
              submitBatch.isPending ? <CircularProgress size={16} /> : null
            }
          >
            {submitBatch.isPending ? "Submitting..." : "Submit"}
          </Button>
        </DialogActions>
      </ClosableDialog>

      <ConfirmDialog
        open={Boolean(cancelTarget) && canEdit}
        onClose={() => setCancelTarget(null)}
        onConfirm={() => {
          handleCancel(cancelTarget);
          setCancelTarget(null);
        }}
        title="Cancel batch job?"
        message="Queued requests are cancelled and requests in progress are asked to stop, but requests already sent may still finish and incur charges."
        confirmLabel="Cancel job"
        confirmColor="error"
        showClose
        isLoading={cancelBatch.isPending}
      />

      {/* Batch Detail Dialog */}
      {selectedJob && (
        <BatchDetailDialog
          key={JSON.stringify([gatewayId, selectedJob])}
          gatewayId={gatewayId}
          batchId={selectedJob}
          keptSeconds={batchConfig?.result_retention_s}
          onClose={closeJob}
          onCancel={requestCancel}
          canCancel={canEdit}
          cancelling={cancelBatch.isPending}
        />
      )}
    </Stack>
  );
};

// ---------------------------------------------------------------------------
// Batch Job Row — reads once and on Check status; only an open detail polls
// status, so the row says when its status was last checked
// ---------------------------------------------------------------------------

// A job's status as the row and the card show it. Every reader of one job
// shares one query (same key), so the card's pill, meta lines and menu read
// it once. Colours come from the one status map (src/utils/runStatus).

const errorStatus = (error) => error?.statusCode ?? error?.response?.status;

// The gateway has no such job any more, and the last answer about it says that
// the time its results were kept is over.
const keptTimeIsOver = (error, batch) =>
  errorStatus(error) === 404 && Date.parse(batch?.expires_at) <= Date.now();

const readFailure = (error, batch) =>
  keptTimeIsOver(error, batch) ? "Expired" : "Read failed";

// How many requests have ended: a gateway that says so tells it while the job
// runs too, the summary comes with the end.
const jobCounts = (batch) => batch?.summary ?? batch?.counts;

const useJobStatus = (gatewayId, job) => {
  const { data, isLoading, error, dataUpdatedAt, errorUpdatedAt, refetch } =
    useBatchStatus(gatewayId, job.batch_id, {
      poll: false,
    });
  const checkedAt = error ? errorUpdatedAt : dataUpdatedAt;
  const status = error ? null : data;
  const batchStatus = error
    ? readFailure(error, data)
    : status?.status || (isLoading ? "Loading" : "Not reported");
  const counts = jobCounts(status);
  const completed = (counts?.completed ?? 0) + (counts?.failed ?? 0);
  const total = status?.total ?? job.total;
  const progress = total > 0 ? (completed / total) * 100 : 0;
  return { batchStatus, checkedAt, total, progress, refetch };
};

const cancellable = (batchStatus) =>
  batchStatus === "pending" || batchStatus === "processing";

const requestCount = (total) =>
  total != null ? `${total} ${total === 1 ? "request" : "requests"}` : null;

// Jobs tracked before submit times were kept have none to show.
const SubmittedAt = ({ value }) => (
  <EventTime value={value} fallback="earlier" />
);

const BatchJobRequests = ({ job, gatewayId }) => {
  const { total } = useJobStatus(gatewayId, job);
  return requestCount(total) || "Request count not reported";
};

const BatchJobChecked = ({ job, gatewayId }) => {
  const { checkedAt } = useJobStatus(gatewayId, job);
  return checkedAt > 0 ? (
    <>
      Checked <EventTime value={checkedAt} />
    </>
  ) : (
    "Status not checked yet"
  );
};

const BatchJobStatusPill = ({ job, gatewayId }) => {
  const { batchStatus } = useJobStatus(gatewayId, job);
  return <StatusBadge status={batchStatus} />;
};

// The row actions as one menu, for the stacked card below 640 px: the same
// actions and the same Owner or Admin gate on Cancel as the table row.
const BatchJobCardActions = ({
  job,
  gatewayId,
  onCancel,
  canCancel,
  onViewDetails,
}) => {
  const [anchor, setAnchor] = useState(null);
  const { batchStatus, refetch } = useJobStatus(gatewayId, job);
  const pick = (fn) => () => {
    setAnchor(null);
    fn();
  };
  const copyReference = async () => {
    try {
      await navigator.clipboard.writeText(job.batch_id);
      enqueueSnackbar("Reference copied", { variant: "success" });
    } catch {
      enqueueSnackbar("Couldn't copy the reference", { variant: "error" });
    }
  };
  return (
    <>
      <IconButton
        aria-label="Actions for this batch job"
        aria-haspopup="menu"
        size="medium"
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={cardMenuAnchor(anchor)}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem onClick={pick(() => onViewDetails(job.batch_id))}>
          View details
        </MenuItem>
        <MenuItem onClick={pick(() => refetch({ cancelRefetch: false }))}>
          Check status
        </MenuItem>
        <MenuItem onClick={pick(copyReference)}>Copy reference</MenuItem>
        {/* Disabled, not hidden, when the job has finished or the viewer
            is not an Owner or Admin. Plain: red is only on the confirm. */}
        <MenuItem
          disabled={!canCancel || !cancellable(batchStatus)}
          onClick={pick(
            () =>
              canCancel && cancellable(batchStatus) && onCancel(job.batch_id),
          )}
        >
          Cancel job
        </MenuItem>
      </Menu>
    </>
  );
};

const BatchJobRow = ({
  job,
  gatewayId,
  onCancel,
  canCancel,
  onViewDetails,
}) => {
  const { batchStatus, checkedAt, total, progress } = useJobStatus(
    gatewayId,
    job,
  );

  return (
    <TableRow sx={{ height: ROW_HEIGHT.twoLine }}>
      <TableCell>
        <Stack direction="row" alignItems="center" spacing={0.5}>
          <Typography variant="body2">
            Submitted <SubmittedAt value={job.submittedAt} />
            {requestCount(total) ? ` · ${requestCount(total)}` : ""}
          </Typography>
          <CopyButton text={job.batch_id} label="Copy reference" />
        </Stack>
      </TableCell>
      <TableCell>
        <Stack spacing={0.5} alignItems="flex-start">
          <StatusBadge status={batchStatus} />
          {batchStatus === "processing" && (
            <LinearProgress
              variant="determinate"
              value={progress}
              sx={{ height: 4, borderRadius: 2, width: 80 }}
            />
          )}
          {checkedAt > 0 && (
            <Typography variant="caption" color="text.secondary">
              Checked <EventTime value={checkedAt} />
            </Typography>
          )}
        </Stack>
      </TableCell>
      <TableCell align="right">
        <BatchJobCardActions
          job={job}
          gatewayId={gatewayId}
          onCancel={onCancel}
          canCancel={canCancel}
          onViewDetails={onViewDetails}
        />
      </TableCell>
    </TableRow>
  );
};

// ---------------------------------------------------------------------------
// Batch Detail Dialog — shows results once complete
// ---------------------------------------------------------------------------

const batchReadError = (error, keptSeconds) => {
  const status = errorStatus(error);
  if (status === 404) {
    const kept = formatKeptFor(keptSeconds);
    return kept === NOT_REPORTED
      ? "Batch job not found or not accessible."
      : `Batch job not found or not accessible. This gateway keeps a batch for at least ${kept} after it ends, so an older one is not found.`;
  }
  if (status === 403) return "You do not have access to this batch job.";
  if (status === 401) return "Sign in again to read this batch job.";
  return "Couldn't load this batch job. Its completion could not be checked.";
};

const BatchDetailDialog = ({
  gatewayId,
  batchId,
  keptSeconds,
  onClose,
  onCancel,
  canCancel,
  cancelling,
}) => {
  const {
    data: batch,
    isLoading,
    error,
    isFetching,
    refetch,
  } = useBatchStatus(gatewayId, batchId);
  const location = useLocation();
  const [expandedIdx, setExpandedIdx] = useState(null);
  const [copyStatus, setCopyStatus] = useState("");
  const [exportStatus, setExportStatus] = useState("");

  const exportResults = async (format) => {
    if (error || isLoading || !gatewayId) return;
    const text = batchResultsExport(batch, batchId, format);
    if (!text) return;
    setExportStatus("");
    try {
      if (format === "copy") {
        await navigator.clipboard.writeText(text);
        setExportStatus("copied");
        return;
      }
      const url = URL.createObjectURL(
        new Blob([text], {
          type:
            format === "jsonl" ? "application/x-ndjson" : "application/json",
        }),
      );
      const link = document.createElement("a");
      try {
        link.href = url;
        link.download = `batch-${batchId.replace(/[^a-zA-Z0-9_-]/g, "_")}-snapshot.${format}`;
        document.body.appendChild(link);
        link.click();
      } finally {
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
    } catch {
      setExportStatus(format === "copy" ? "copy-failed" : "download-failed");
    }
  };

  const copyLink = async () => {
    const link = new URL(
      location.pathname + location.search + location.hash,
      window.location.origin,
    );
    link.searchParams.set("tab", "batch-jobs");
    link.searchParams.set("batch_id", batchId);
    try {
      await navigator.clipboard.writeText(link.toString());
      setCopyStatus("copied");
    } catch {
      setCopyStatus("failed");
    }
  };

  const summary = batch?.summary;
  const counts = jobCounts(batch);
  const results = Array.isArray(batch?.results) ? batch.results : [];
  const isTerminal = ["completed", "failed", "cancelled"].includes(
    batch?.status,
  );
  const unknownCompletion = batch?.outcome === "unknown";
  const isRunning =
    !unknownCompletion && ["pending", "processing"].includes(batch?.status);
  const readError = typeof batch?.error === "string" ? batch.error : "";
  const reportedError = [readError, batchEndReason(batch?.error_code)]
    .filter(Boolean)
    .join(" ");
  const canRetry =
    error ||
    !batch?.status ||
    unknownCompletion ||
    readError ||
    batch?.status === "failed";
  const hasProgress =
    batch?.total > 0 && counts?.completed != null && counts?.failed != null;
  // The gateway gives no reason of its own when each request ended in an error.
  const allFailed = batch?.total > 0 && summary?.failed === batch.total;

  return (
    <ClosableDialog
      open
      onClose={onClose}
      closeLabel="Close batch details"
      maxWidth="lg"
      fullWidth
      aria-labelledby="batch-details-title"
    >
      <DialogTitle component="div">
        <Stack direction="row" alignItems="center" spacing={1}>
          <Typography variant="h6" component="h2" id="batch-details-title">
            Batch details
          </Typography>
          <StatusBadge
            status={
              error
                ? readFailure(error, batch)
                : batch?.status || (isLoading ? "Loading" : "Not reported")
            }
          />
        </Stack>
      </DialogTitle>
      <DialogContent dividers>
        {copyStatus === "copied" && (
          <Typography role="status" variant="body2" sx={{ mb: 2 }}>
            Job link copied
          </Typography>
        )}
        {copyStatus === "failed" && (
          <Alert severity="warning" sx={{ mb: 2 }}>
            Could not copy the job link. Copy the address from your browser
            instead.
          </Alert>
        )}
        {!gatewayId ? (
          <Alert severity="info">
            Select a gateway to read this batch job.
          </Alert>
        ) : keptTimeIsOver(error, batch) ? (
          <Alert severity="info">
            The results of this batch job were kept until{" "}
            <EventTime value={batch.expires_at} />. The gateway does not have
            them any more.
          </Alert>
        ) : error ? (
          <Alert
            severity="error"
            action={
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                onClick={() => refetch()}
                disabled={isFetching}
              >
                Try again
              </Button>
            }
          >
            {batchReadError(error, keptSeconds)} Trying again reads status only;
            it does not submit or cancel work.
          </Alert>
        ) : isLoading ? (
          <Stack
            spacing={2}
            sx={{ py: 3 }}
            role="status"
            aria-label="Loading batch job"
          >
            <Skeleton variant="rounded" height={60} />
            <Skeleton variant="rounded" height={200} />
          </Stack>
        ) : !batch ? (
          <Alert severity="warning">
            Batch status was not reported. Try again to read it.
          </Alert>
        ) : (
          <Stack spacing={2}>
            {unknownCompletion ? (
              <Alert severity="warning">
                Completion unknown.{" "}
                {reportedError ||
                  "The gateway did not report whether this work completed."}{" "}
                Reopening or trying this status read again does not resubmit
                work.
              </Alert>
            ) : batch.status === "failed" ? (
              <Alert severity="error">
                Batch failed. {reportedError || (allFailed && ALL_FAILED)}
              </Alert>
            ) : reportedError ? (
              <Alert severity="warning">{reportedError}</Alert>
            ) : !batch.status ? (
              <Alert severity="warning">
                Batch status was not reported. Try again to read it.
              </Alert>
            ) : null}
            {/* Show only reported counts; missing summaries are not zeroes. */}
            <MetricStrip
              wrap
              items={[
                {
                  key: "total",
                  label: "Total",
                  value: batch.total ?? "Not reported",
                },
                {
                  key: "completed",
                  label: "Completed",
                  value: counts?.completed ?? "Not reported",
                },
                {
                  key: "failed",
                  label: "Failed",
                  value: counts?.failed ?? "Not reported",
                },
                {
                  key: "cancelled",
                  label: "Cancelled",
                  value: counts?.cancelled ?? "Not reported",
                },
                {
                  key: "cost",
                  label: "Total cost",
                  value: batchTotalKnown(batch)
                    ? formatExactMoney(summary.total_cost, {
                        minimumFractionDigits: 4,
                      })
                    : "Cost not available",
                },
                {
                  key: "tokens",
                  label: "Tokens",
                  value:
                    summary?.total_input_tokens != null &&
                    summary?.total_output_tokens != null
                      ? summary.total_input_tokens + summary.total_output_tokens
                      : "Not reported",
                },
              ]}
            />

            {isTerminal && batch.expires_at && (
              <Typography variant="body2" color="text.secondary">
                Results can be read until <EventTime value={batch.expires_at} />
                .
              </Typography>
            )}

            {isRunning && (
              <LinearProgress
                sx={{ borderRadius: 2 }}
                variant={hasProgress ? "determinate" : "indeterminate"}
                value={
                  hasProgress
                    ? ((counts.completed + counts.failed) / batch.total) * 100
                    : 0
                }
              />
            )}

            {results.length > 0 && (
              <Stack spacing={1}>
                <Typography variant="body2" color="text.secondary">
                  {isTerminal && !unknownCompletion
                    ? "Terminal job snapshot"
                    : isRunning
                      ? "Partial running snapshot"
                      : "Partial snapshot"}
                  : exports include only the {results.length} loaded results,
                  not a guarantee of complete output. JSONL starts with snapshot
                  metadata, then one result per line.
                </Typography>
                <Stack direction="row" gap={1} flexWrap="wrap">
                  <Button
                    variant="outlined"
                    onClick={() => exportResults("json")}
                  >
                    Download JSON
                  </Button>
                  <Button
                    variant="outlined"
                    onClick={() => exportResults("jsonl")}
                  >
                    Download JSONL
                  </Button>
                  <Button
                    variant="outlined"
                    onClick={() => exportResults("copy")}
                  >
                    Copy results
                  </Button>
                </Stack>
                {exportStatus === "copied" && (
                  <Typography role="status" variant="body2">
                    Results copied
                  </Typography>
                )}
                {exportStatus === "copy-failed" && (
                  <Alert severity="warning">
                    Could not copy results. Try downloading instead.
                  </Alert>
                )}
                {exportStatus === "download-failed" && (
                  <Alert severity="warning">
                    Could not download results. Try copying instead.
                  </Alert>
                )}
              </Stack>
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
                      <TableCell>Input tokens</TableCell>
                      <TableCell>Output tokens</TableCell>
                      <TableCell>Response</TableCell>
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
                            <StatusBadge status={r.status} />
                          </TableCell>
                          <TableCell>
                            {batchChargeKnown(r.cost, r.cost_known)
                              ? formatExactMoney(r.cost, {
                                  minimumFractionDigits: 4,
                                })
                              : "Not available"}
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
                              width={16}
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
                                  typography: "code_sm",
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
              <GatewayEmptyState
                icon="inbox"
                title="No results available"
                description="The gateway reported no results for this job."
              />
            )}
          </Stack>
        )}
      </DialogContent>
      <DialogActions>
        {/* The copy actions sit together on the left; job actions right. */}
        <Stack
          direction="row"
          alignItems="center"
          gap={0.5}
          sx={{ mr: "auto" }}
        >
          <Button variant="outlined" onClick={copyLink}>
            Copy job link
          </Button>
          <CopyButton text={batchId} label="Copy reference" />
        </Stack>
        {!error && !isLoading && isRunning && (
          <GatewayAdminOnly allowed={canCancel}>
            <Button
              variant="outlined"
              disabled={!canCancel || !gatewayId || cancelling}
              onClick={() => onCancel(batchId)}
            >
              Cancel job
            </Button>
          </GatewayAdminOnly>
        )}
        {canRetry && !error && (
          <Button
            variant="outlined"
            onClick={() => refetch()}
            disabled={!gatewayId || isFetching}
          >
            Try again
          </Button>
        )}
        <Button variant="text" color="inherit" onClick={onClose}>
          Close
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

export default BatchJobsTab;
