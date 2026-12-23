import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Collapse from "@mui/material/Collapse";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Switch from "@mui/material/Switch";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { alpha } from "@mui/material/styles";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link as RouterLink } from "react-router-dom";

import Link from "@mui/material/Link";

import { ClosableDialog } from "src/components/custom-dialog";
import { buildObserveLink } from "src/sections/omega/shared/observeLinks";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import {
  formatTraceLatency,
  formatTraceTimestamp,
  isObserveTracesSupported,
  observeTracesKey,
  useDeploymentObserveTraces,
} from "../api/observeTracesApi";
import { deploymentKeys, newIdempotencyKey, useScope } from "../api/queries";
import { useSecrets } from "../secrets/useSecrets";
import ObserveTracingSection, {
  TracingProjectAndSamplingFields,
} from "../components/ObserveTracingSection";
import ScalingControlsSection from "../components/ScalingControlsSection";
import { isBusy, relativeTime } from "../lib/format";
import DeploymentSettingsSections from "./settings/DeploymentSettingsSections";
import {
  MISSING_ENDPOINT_URL_COPY,
  deriveDeploymentStatus,
  formatReplicaSummary,
} from "../lib/deploymentStatus";
import { deploymentPath } from "../lib/links";
import {
  autoInjectedOtlpVars,
  capacityRateSummary,
  formatSampleRate,
  maxConcurrentCalls,
  normalizeScaling,
  normalizeTracing,
  readScaleContract,
  warmReplicaEstimateCopy,
} from "../lib/scalingTracing";
import { useDeploymentPlan } from "../lib/useDeploymentPlan";
import { RollbackDialog } from "./actions";
import { SCALE_CONFLICT_COPY, isConflict } from "./actions/actionCopy";

const MONO = '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

const SAMPLE_PROMPTS = [
  "Check system health and summarize current triage queue status.",
  "Classify this ticket: 'API returning 502 on /v1/chat/completions in us-central1'",
  "Draft a concise root-cause update for an enterprise customer.",
];

export function TestEndpointPanel({
  deployment,
  compact = false,
  healthProbe = null,
}) {
  const api = useDeploymentsApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const [prompt, setPrompt] = useState(SAMPLE_PROMPTS[0]);
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const statusInfo = deriveDeploymentStatus(deployment, healthProbe);
  const { endpointUrl, canTest } = statusInfo;

  const invoke = async (overridePrompt) => {
    const text = String(overridePrompt ?? prompt).trim();
    if (!canTest || !text || running) return;
    setRunning(true);
    setError("");
    const started = performance.now();
    try {
      const data = await api.invokeEndpoint(deployment.id, {
        input: text,
        prompt: text,
      });
      const elapsed = Math.round(performance.now() - started);
      setResult({
        status: data?.status ?? 200,
        latencyMs: data?.latency_ms ?? data?.latencyMs ?? elapsed,
        model: data?.model || deployment.runtime || null,
        revision: data?.revision || deployment.liveRevision || deployment.revision,
        output:
          data?.output ||
          data?.response ||
          data?.result?.output ||
          JSON.stringify(data, null, 2),
        raw: data,
      });
      queryClient.invalidateQueries({
        queryKey: ["deployment-logs-live", scope, deployment.id],
      });
      queryClient.invalidateQueries({
        queryKey: ["omega-deployment-observe-traces", scope, deployment.id],
      });
      queryClient.invalidateQueries({
        queryKey: deploymentKeys.one(scope, deployment.id),
      });
    } catch (err) {
      setError(err?.message || "Invocation failed.");
    } finally {
      setRunning(false);
    }
  };

  return (
    <Box
      data-testid="deployment-test-endpoint-panel"
      sx={{
        p: compact ? 0 : 2.5,
        border: compact ? "none" : "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        bgcolor: compact ? "transparent" : "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
      }}
    >
      {!compact && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Box>
            <Typography typography="s1" fontWeight={600}>
              Live Endpoint Tester
            </Typography>
            <Typography typography="s3" color="text.secondary">
              {endpointUrl ? (
                <>
                  Send a real request to{" "}
                  <Box component="span" sx={{ fontFamily: MONO }}>
                    {`POST ${endpointUrl}/v1/invoke`}
                  </Box>
                </>
              ) : (
                MISSING_ENDPOINT_URL_COPY
              )}
            </Typography>
          </Box>
          <Chip
            size="small"
            data-testid="deployment-active-revision-chip"
            data-status-role={statusInfo.role}
            color={statusInfo.muiColor}
            variant="outlined"
            label={`Active: ${deployment.liveRevision || deployment.revision || "—"}`}
          />
        </Box>
      )}

      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
        {SAMPLE_PROMPTS.map((sample, idx) => (
          <Chip
            key={idx}
            size="small"
            variant="outlined"
            disabled={!canTest || running}
            label={sample.length > 48 ? `${sample.slice(0, 48)}…` : sample}
            onClick={() => {
              if (!canTest || running) return;
              setPrompt(sample);
              invoke(sample);
            }}
            sx={{ cursor: canTest ? "pointer" : "default" }}
          />
        ))}
      </Box>

      <Box
        component="form"
        onSubmit={(e) => {
          e.preventDefault();
          invoke();
        }}
        sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}
      >
        <TextField
          size="small"
          multiline
          minRows={2}
          label="Request payload / prompt"
          value={prompt}
          disabled={!canTest}
          onChange={(e) => setPrompt(e.target.value)}
          inputProps={{ "data-testid": "deployment-invoke-input" }}
          fullWidth
        />
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <LoadingButton
            type="submit"
            variant="contained"
            color="primary"
            size="small"
            loading={running}
            disabled={!canTest || !prompt.trim()}
            data-testid="deployment-invoke-submit"
          >
            Send live request
          </LoadingButton>
          {result && (
            <Typography typography="s3" color="success.main" fontWeight={600}>
              HTTP {result.status} OK · {result.latencyMs} ms{result.model ? ` · ${result.model}` : ""}
            </Typography>
          )}
        </Box>
      </Box>

      {error && <Alert severity="error">{error}</Alert>}

      {result && (
        <Box
          data-testid="deployment-invoke-result"
          sx={{
            borderRadius: 1.25,
            border: "1px solid",
            borderColor: "divider",
            overflow: "hidden",
          }}
        >
          <Box
            sx={{
              px: 1.5,
              py: 0.75,
              bgcolor: (theme) => alpha(theme.palette.success.main, 0.1),
              borderBottom: "1px solid",
              borderColor: "divider",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 1,
            }}
          >
            <Typography typography="s3" fontWeight={600} color="success.main">
              200 OK · Live Response ({result.revision})
            </Typography>
            <Typography typography="s3" color="text.secondary" sx={{ fontFamily: MONO }}>
              {result.latencyMs}ms{result.model ? ` · ${result.model}` : ""}
            </Typography>
          </Box>
          <Box sx={{ p: 1.5, bgcolor: "background.default" }}>
            <Typography typography="s2" sx={{ whiteSpace: "pre-wrap", mb: 1.25 }}>
              {result.output}
            </Typography>
            <Box
              component="pre"
              sx={{
                m: 0,
                p: 1.25,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
                color: "text.primary",
                fontFamily: MONO,
                fontSize: 10,
                overflowX: "auto",
                maxHeight: 200,
              }}
            >
              {JSON.stringify(result.raw, null, 2)}
            </Box>
          </Box>
        </Box>
      )}
    </Box>
  );
}

TestEndpointPanel.propTypes = {
  deployment: PropTypes.object.isRequired,
  compact: PropTypes.bool,
  healthProbe: PropTypes.object,
};

export function TestEndpointDialog({
  open,
  onClose,
  deployment,
  healthProbe = null,
}) {
  const { endpointUrl } = deriveDeploymentStatus(deployment, healthProbe);
  return (
    <ClosableDialog open={open} onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle>
        <Typography typography="m1" fontWeight={600}>
          Test Endpoint · {deployment.name}
        </Typography>
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ fontFamily: endpointUrl ? MONO : undefined }}
        >
          {endpointUrl ? `POST ${endpointUrl}/v1/invoke` : MISSING_ENDPOINT_URL_COPY}
        </Typography>
      </DialogTitle>
      <DialogContent sx={{ pt: 1 }}>
        <TestEndpointPanel
          deployment={deployment}
          healthProbe={healthProbe}
          compact
        />
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button onClick={onClose} variant="outlined" color="inherit" size="small">
          Close
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

TestEndpointDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  deployment: PropTypes.object.isRequired,
  healthProbe: PropTypes.object,
};

export function DeploymentOverviewMetrics({ deployment, healthProbe = null }) {
  const metrics = deployment.metrics || {};
  const statusInfo = deriveDeploymentStatus(deployment, healthProbe);
  const replicaSummary = formatReplicaSummary(statusInfo.replicas);
  const scaling = normalizeScaling(deployment.scale ?? deployment.scaling);
  const tracing = normalizeTracing(deployment.tracing, deployment.observe);

  const hasLatency =
    metrics.p50Ms !== undefined && metrics.p50Ms !== null;
  const kpis = [
    {
      label: "Throughput",
      value:
        metrics.reqPerMin !== undefined && metrics.reqPerMin !== null
          ? `${metrics.reqPerMin} req/min`
          : "—",
      sub:
        metrics.reqPerMin !== undefined && metrics.reqPerMin !== null
          ? "Live 5-min rolling window"
          : "No traffic recorded yet",
    },
    {
      label: "Latency (p50 / p95)",
      value: hasLatency
        ? `${metrics.p50Ms} ms / ${metrics.p95Ms ?? "—"} ms`
        : "—",
      sub: deployment.healthProbe || (hasLatency ? "Observed response latency" : "No latency telemetry yet"),
    },
    {
      label: "Error Rate",
      value:
        metrics.errorRatePct !== undefined && metrics.errorRatePct !== null
          ? `${metrics.errorRatePct}%`
          : "—",
      sub:
        metrics.uptimePct !== undefined && metrics.uptimePct !== null
          ? `Uptime ${metrics.uptimePct}% (30d)`
          : "No error telemetry yet",
    },
    {
      label: "Active Revision",
      value: String(deployment.liveRevision || deployment.revision || "—"),
      sub: deployment.strategy ? `${replicaSummary} · ${deployment.strategy}` : replicaSummary,
    },
  ];

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>
      {/* 4 KPI cards */}
      <Box
        data-testid="deployment-metrics-grid"
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "repeat(2, minmax(0, 1fr))",
            md: "repeat(4, minmax(0, 1fr))",
          },
          gap: 1.5,
        }}
      >
        {kpis.map((k) => (
          <Box
            key={k.label}
            sx={{
              p: 2,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1.5,
              bgcolor: "background.paper",
            }}
          >
            <Typography typography="s3" color="text.secondary" fontWeight={500}>
              {k.label}
            </Typography>
            <Typography
              typography="m2"
              fontWeight={600}
              sx={{ mt: 0.5, fontVariantNumeric: "tabular-nums" }}
            >
              {k.value}
            </Typography>
            <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }} noWrap>
              {k.sub}
            </Typography>
          </Box>
        ))}
      </Box>

      {/* Autoscaling & Observe Tracing summary strip */}
      <Box
        data-testid="deployment-overview-scaling-card"
        sx={{
          p: 2,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1.5,
          bgcolor: "background.paper",
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
            <Typography typography="s1" fontWeight={600}>
              Scaling &amp; Concurrency
            </Typography>
            <Chip
              size="small"
              label={
                scaling.minReplicas === 0
                  ? `0–${scaling.maxReplicas} replicas · Scale-to-Zero ($0 idle)`
                  : `${scaling.minReplicas}–${scaling.maxReplicas} replicas · Always-Warm`
              }
              sx={(theme) => ({
                fontWeight: 600,
                fontVariantNumeric: "tabular-nums",
                bgcolor: alpha(
                  scaling.minReplicas === 0
                    ? theme.palette.success.main
                    : theme.palette.primary.main,
                  0.12,
                ),
                color: scaling.minReplicas === 0 ? "success.main" : "primary.main",
              })}
            />
            <Chip
              size="small"
              variant="outlined"
              label={`${scaling.concurrencyPerReplica} conc/replica · ${maxConcurrentCalls(scaling).toLocaleString("en-US")} max`}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            />
            <Chip
              size="small"
              variant="outlined"
              color={tracing.enabled && tracing.projectId ? "success" : "default"}
              label={
                tracing.enabled && tracing.projectId
                  ? `Tracing → ${tracing.projectName || tracing.projectId} (${formatSampleRate(tracing.sampleRate)})`
                  : "Tracing off · $0 zero-retention"
              }
              sx={{ fontVariantNumeric: "tabular-nums" }}
            />
          </Box>
          <Button
            component={RouterLink}
            to={deploymentPath(deployment.id, "settings")}
            size="small"
            variant="outlined"
            color="inherit"
            data-testid="overview-configure-scaling-btn"
          >
            Configure scaling &amp; tracing
          </Button>
        </Box>
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          {warmReplicaEstimateCopy(scaling.minReplicas)}
          {scaling.minReplicas === 0
            ? ` Idle scale-to-zero after ${scaling.idleScaleToZeroSeconds}s.`
            : ""}
        </Typography>
        <Typography
          typography="s3"
          color="text.primary"
          sx={{ fontFamily: MONO, fontSize: 11, fontVariantNumeric: "tabular-nums" }}
        >
          {capacityRateSummary(scaling)}
        </Typography>
      </Box>

      {/* Inline live Test Endpoint panel */}
      <TestEndpointPanel deployment={deployment} healthProbe={healthProbe} />
    </Box>
  );
}

DeploymentOverviewMetrics.propTypes = {
  deployment: PropTypes.object.isRequired,
  healthProbe: PropTypes.object,
};

export function DeploymentLiveLogs({ deployment }) {
  const api = useDeploymentsApi();
  const scope = useScope();
  const [search, setSearch] = useState("");
  const [level, setLevel] = useState("all");
  const [autoRefresh, setAutoRefresh] = useState(true);

  const logsQuery = useQuery({
    queryKey: ["deployment-logs-live", scope, deployment.id],
    queryFn: () => api.logsList(deployment.id),
    refetchInterval: autoRefresh ? 6000 : false,
  });

  const logs = useMemo(() => {
    const raw = logsQuery.data ?? deployment.logs ?? [];
    const q = search.trim().toLowerCase();
    return raw.filter((item) => {
      if (level !== "all" && String(item.level || "info").toLowerCase() !== level) {
        return false;
      }
      if (!q) return true;
      return (
        String(item.message || "").toLowerCase().includes(q) ||
        String(item.revision || "").toLowerCase().includes(q)
      );
    });
  }, [deployment.logs, level, logsQuery.data, search]);

  return (
    <Box
      data-testid="deployment-live-logs"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      <Box
        sx={{
          p: 1.5,
          display: "flex",
          alignItems: "center",
          gap: 1.5,
          flexWrap: "wrap",
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <TextField
          size="small"
          placeholder="Filter logs by message or revision..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          sx={{ minWidth: 240, flex: 1 }}
        />
        <TextField
          select
          size="small"
          value={level}
          onChange={(e) => setLevel(e.target.value)}
          sx={{ minWidth: 120 }}
        >
          <MenuItem value="all">All levels</MenuItem>
          <MenuItem value="info">Info</MenuItem>
          <MenuItem value="warn">Warn</MenuItem>
          <MenuItem value="error">Error</MenuItem>
        </TextField>
        <FormControlLabel
          control={
            <Switch
              size="small"
              checked={autoRefresh}
              onChange={(e) => setAutoRefresh(e.target.checked)}
            />
          }
          label={<Typography typography="s3">Auto-refresh</Typography>}
          sx={{ mr: 0 }}
        />
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => logsQuery.refetch()}
          disabled={logsQuery.isFetching}
        >
          Refresh
        </Button>
      </Box>

      <Box
        sx={{
          p: 2,
          minHeight: 280,
          maxHeight: 440,
          overflowY: "auto",
          bgcolor: "background.neutral",
          color: "text.primary",
          fontFamily: MONO,
          fontSize: 11,
          display: "flex",
          flexDirection: "column",
          gap: 0.75,
        }}
      >
        {logs.length === 0 ? (
          <Typography sx={{ fontFamily: MONO, fontSize: 11, color: "text.secondary" }}>
            No matching log entries. Use Test Endpoint to generate live invocations.
          </Typography>
        ) : (
          logs.map((entry, idx) => (
            <Box
              key={`${entry.ts || idx}-${idx}`}
              sx={{ display: "flex", alignItems: "baseline", gap: 1.5 }}
            >
              <Typography
                component="span"
                sx={{ fontFamily: MONO, fontSize: 10, color: "text.tertiary", flexShrink: 0 }}
              >
                {entry.ts ? new Date(entry.ts).toLocaleTimeString() : "--:--:--"}
              </Typography>
              <Typography
                component="span"
                sx={{
                  fontFamily: MONO,
                  fontSize: 10,
                  width: 44,
                  flexShrink: 0,
                  color:
                    entry.level === "error"
                      ? "status.danger.fg"
                      : entry.level === "warn"
                        ? "status.warning.fg"
                        : "status.success.fg",
                }}
              >
                {entry.level || "info"}
              </Typography>
              {entry.revision && (
                <Typography
                  component="span"
                  sx={{ fontFamily: MONO, fontSize: 10, color: "status.info.fg", flexShrink: 0 }}
                >
                  [{entry.revision}]
                </Typography>
              )}
              <Typography
                component="span"
                sx={{ fontFamily: MONO, fontSize: 11, color: "text.primary", wordBreak: "break-word" }}
              >
                {entry.message}
              </Typography>
            </Box>
          ))
        )}
      </Box>
    </Box>
  );
}

DeploymentLiveLogs.propTypes = {
  deployment: PropTypes.object.isRequired,
};

export function DeploymentRevisionsPane({ deployment }) {
  const api = useDeploymentsApi();
  const scope = useScope();
  const [rollbackTarget, setRollbackTarget] = useState(null);

  const revQuery = useQuery({
    queryKey: ["deployment-revisions-live", scope, deployment.id],
    queryFn: () => api.revisionsList(deployment.id),
    enabled:
      typeof api?.revisionsList === "function" &&
      !Array.isArray(deployment.revisions),
  });

  const revisions = revQuery.data ?? deployment.revisions ?? [];
  const liveRev = String(deployment.liveRevision || deployment.revision || "");
  const liveRevisionRecord =
    revisions.find((r) => r.revision === deployment.liveRevision) || null;

  return (
    <Box data-testid="deployment-revisions-pane" sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1.5,
          overflow: "hidden",
          bgcolor: "background.paper",
        }}
      >
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Revision</TableCell>
              <TableCell>Status / Traffic</TableCell>
              <TableCell>Commit</TableCell>
              <TableCell>Summary & Diff vs Live</TableCell>
              <TableCell>Deployed</TableCell>
              <TableCell align="right">Action</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {revisions.map((rev) => {
              const revId = String(rev.revision || rev.id);
              const isLive = rev.status === "live" || revId === liveRev;
              return (
                <TableRow key={revId} hover>
                  <TableCell sx={{ fontFamily: MONO, fontWeight: 600 }}>
                    {revId}
                  </TableCell>
                  <TableCell>
                    <Chip
                      size="small"
                      color={isLive ? "success" : "default"}
                      variant={isLive ? "filled" : "outlined"}
                      label={isLive ? `Live · ${rev.trafficPct ?? 100}%` : rev.status || "archived"}
                    />
                  </TableCell>
                  <TableCell sx={{ fontFamily: MONO, fontSize: 11, color: "text.secondary" }}>
                    {rev.commit || "—"}
                  </TableCell>
                  <TableCell>
                    <Typography typography="s2">{rev.summary || "Deployment build"}</Typography>
                    <Typography typography="s3" color="text.secondary">
                      {isLive ? "Matches active production traffic" : `Differs from ${liveRev} · ${rev.author || "Workspace"}`}
                    </Typography>
                  </TableCell>
                  <TableCell sx={{ color: "text.secondary", whiteSpace: "nowrap" }}>
                    {rev.createdAt ? relativeTime(rev.createdAt) : "—"}
                  </TableCell>
                  <TableCell align="right">
                    {isLive ? (
                      <Typography typography="s3" color="success.main" fontWeight={600}>
                        Serving
                      </Typography>
                    ) : (
                      <Button
                        size="small"
                        variant="outlined"
                        color="inherit"
                        disabled={
                          !Number.isSafeInteger(rev.revision) ||
                          rev.revision < 1 ||
                          rev.liveAt === null ||
                          deployment.liveRevision === null ||
                          deployment.liveRevision === undefined ||
                          isBusy(deployment.status)
                        }
                        onClick={() => setRollbackTarget(rev)}
                        data-testid={`rollback-to-${revId}`}
                      >
                        Rollback
                      </Button>
                    )}
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </Box>
      {rollbackTarget && (
        <RollbackDialog
          deployment={deployment}
          target={rollbackTarget}
          liveRevisionRecord={liveRevisionRecord}
          onClose={() => setRollbackTarget(null)}
        />
      )}
    </Box>
  );
}

DeploymentRevisionsPane.propTypes = {
  deployment: PropTypes.object.isRequired,
};

export function DeploymentTracesPane({ deployment }) {
  const api = useDeploymentsApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const tracing = useMemo(
    () => normalizeTracing(deployment.tracing, deployment.observe),
    [deployment.observe, deployment.tracing],
  );
  const isTracingActive = Boolean(tracing.enabled && tracing.projectId);

  const [draft, setDraft] = useState(() => ({
    ...tracing,
    enabled: true,
  }));
  const [configuring, setConfiguring] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setDraft({
      ...tracing,
      enabled: true,
    });
  }, [deployment.id, tracing]);

  const observeSupported = isObserveTracesSupported();
  const tracesQuery = useDeploymentObserveTraces({
    projectId: tracing.projectId,
    deploymentId: deployment.id,
    enabled: isTracingActive,
  });
  const tracesUnavailable =
    !observeSupported || tracesQuery.data?.supported === false;
  const traces = tracesQuery.data?.traces ?? [];

  const persistTracing = async (payload, successMsg) => {
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateTracing(deployment.id, payload);
      if (updated?.id) {
        queryClient.setQueryData(deploymentKeys.one(scope, deployment.id), updated);
      }
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: deploymentKeys.one(scope, deployment.id),
        }),
        queryClient.invalidateQueries({ queryKey: deploymentKeys.list(scope) }),
        queryClient.invalidateQueries({
          queryKey: observeTracesKey(scope, deployment.id, tracing.projectId),
        }),
      ]);
      setNotice(successMsg);
      setConfiguring(false);
    } catch (err) {
      setError(err?.message || "Failed to update tracing configuration.");
    } finally {
      setSaving(false);
    }
  };

  const observeHref =
    (isTracingActive &&
      buildObserveLink({
        projectId: tracing.projectId,
        deploymentId: deployment.id,
      })) ||
    (isTracingActive
      ? `/dashboard/observe/${encodeURIComponent(tracing.projectId)}/llm-tracing`
      : null);

  if (!isTracingActive) {
    return (
      <Box
        data-testid="deployment-traces-off-card"
        sx={{
          p: { xs: 2, sm: 3 },
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1.5,
          bgcolor: "background.paper",
          display: "flex",
          flexDirection: "column",
          gap: 2,
          maxWidth: 720,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
          <Typography typography="m2" fontWeight={600} color="text.primary">
            Tracing is off for this deployment
          </Typography>
          <Chip
            size="small"
            label="$0 zero-retention"
            variant="outlined"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          />
        </Box>
        <Typography typography="s2" color="text.secondary">
          Basic health checks and replica metrics continue to run at $0. Link an Observe project
          below to auto-inject OTLP tracing and inspect every invocation span here.
        </Typography>

        <TracingProjectAndSamplingFields
          value={draft}
          onChange={setDraft}
          deploymentName={deployment.name}
          disabled={saving}
        />

        {error && <Alert severity="error">{error}</Alert>}
        {notice && <Alert severity="success">{notice}</Alert>}

        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, flexWrap: "wrap" }}>
          <LoadingButton
            variant="contained"
            color="primary"
            size="small"
            loading={saving}
            disabled={!draft.projectId}
            onClick={() =>
              persistTracing(
                {
                  enabled: true,
                  projectId: draft.projectId,
                  projectName: draft.projectName || draft.projectId,
                  sampleRate: draft.sampleRate,
                },
                `Tracing enabled → ${draft.projectName || draft.projectId}.`,
              )
            }
            data-testid="start-tracing-btn"
          >
            Start tracing
          </LoadingButton>
          <Typography typography="s3" color="text.secondary">
            Applies immediately with zero manual env-var setup.
          </Typography>
        </Box>
      </Box>
    );
  }

  return (
    <Box
      data-testid="deployment-traces-pane"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      {/* Active Tracing Status Bar */}
      <Box
        data-testid="tracing-active-bar"
        sx={{
          p: 1.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1.5,
          bgcolor: "background.paper",
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
            <Chip
              size="small"
              data-testid="tracing-active-pill"
              label={`Tracing active → ${tracing.projectName || tracing.projectId}`}
              icon={
                <Box
                  component="span"
                  sx={{
                    width: 7,
                    height: 7,
                    borderRadius: "50%",
                    ml: 1,
                    bgcolor: "success.main",
                  }}
                />
              }
              sx={(theme) => ({
                fontWeight: 600,
                bgcolor: alpha(theme.palette.success.main, 0.12),
                color: "success.main",
              })}
            />
            <Chip
              size="small"
              variant="outlined"
              data-testid="tracing-sample-pill"
              label={`Sample: ${formatSampleRate(tracing.sampleRate)}`}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            />
          </Box>

          <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
            {observeHref && (
              <Button
                component={RouterLink}
                to={observeHref}
                size="small"
                variant="outlined"
                color="primary"
                data-testid="open-in-observe-link"
              >
                Open in Observe ↗
              </Button>
            )}
            <Button
              size="small"
              variant="text"
              color="inherit"
              onClick={() => setConfiguring((v) => !v)}
              data-testid="configure-tracing-btn"
            >
              {configuring ? "Close config" : "Configure"}
            </Button>
            <LoadingButton
              size="small"
              variant="text"
              color="warning"
              loading={saving}
              onClick={() =>
                persistTracing(
                  { ...tracing, enabled: false },
                  "Tracing paused ($0 zero-retention).",
                )
              }
              data-testid="pause-tracing-btn"
            >
              Pause tracing
            </LoadingButton>
          </Box>
        </Box>

        <Collapse in={configuring} unmountOnExit>
          <Box
            sx={{
              pt: 1.5,
              borderTop: "1px solid",
              borderColor: "divider",
              display: "flex",
              flexDirection: "column",
              gap: 1.5,
            }}
          >
            <TracingProjectAndSamplingFields
              value={draft}
              onChange={setDraft}
              deploymentName={deployment.name}
              disabled={saving}
            />
            <Box sx={{ display: "flex", justifyContent: "flex-end", gap: 1 }}>
              <Button
                size="small"
                color="inherit"
                onClick={() => setConfiguring(false)}
                disabled={saving}
              >
                Cancel
              </Button>
              <LoadingButton
                size="small"
                variant="contained"
                loading={saving}
                disabled={!draft.projectId}
                onClick={() =>
                  persistTracing(
                    {
                      enabled: true,
                      projectId: draft.projectId,
                      projectName: draft.projectName || draft.projectId,
                      sampleRate: draft.sampleRate,
                    },
                    "Updated tracing configuration.",
                  )
                }
                data-testid="save-inline-tracing-btn"
              >
                Save changes
              </LoadingButton>
            </Box>
          </Box>
        </Collapse>
      </Box>

      {error && <Alert severity="error">{error}</Alert>}
      {notice && <Alert severity="success">{notice}</Alert>}

      {tracesQuery.isError && !tracesUnavailable && (
        <Alert severity="error" data-testid="traces-error-alert">
          {tracesQuery.error?.message || "Could not load Observe traces for this deployment."}
        </Alert>
      )}

      {/* Traces table */}
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1.5,
          overflowX: "auto",
          bgcolor: "background.paper",
        }}
      >
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Timestamp</TableCell>
              <TableCell>Status</TableCell>
              <TableCell>Revision</TableCell>
              <TableCell>Latency</TableCell>
              <TableCell>Trace</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {tracesUnavailable ? (
              <TableRow data-testid="traces-unsupported-state">
                <TableCell colSpan={5} sx={{ py: 3, textAlign: "center", color: "text.secondary" }}>
                  Live trace rows could not be loaded here — use Open in Observe to inspect runs.
                </TableCell>
              </TableRow>
            ) : tracesQuery.isLoading ? (
              <TableRow data-testid="traces-loading-state">
                <TableCell colSpan={5} sx={{ py: 3, textAlign: "center", color: "text.secondary" }}>
                  Loading Observe traces…
                </TableCell>
              </TableRow>
            ) : traces.length === 0 ? (
              <TableRow data-testid="traces-empty-state">
                <TableCell colSpan={5} sx={{ py: 3, textAlign: "center", color: "text.secondary" }}>
                  No invocations recorded yet — run a request in Test Endpoint or inspect Observe.
                </TableCell>
              </TableRow>
            ) : (
              traces.map((trace, idx) => {
                const traceHref = buildObserveLink({
                  projectId: tracing.projectId,
                  deploymentId: deployment.id,
                  deploymentName: deployment.name,
                  ...(trace.traceId ? { traceId: trace.traceId } : {}),
                  ...(trace.revision ? { revision: trace.revision } : {}),
                  returnTo: deploymentPath(deployment.id, "runs"),
                });
                return (
                  <TableRow
                    key={trace.traceId || `trace-${idx}`}
                    data-testid={`trace-row-${idx}`}
                    hover
                  >
                    <TableCell sx={{ fontFamily: MONO, fontSize: 11, whiteSpace: "nowrap" }}>
                      {formatTraceTimestamp(trace.timestamp)}
                    </TableCell>
                    <TableCell>
                      <Chip
                        size="small"
                        variant="outlined"
                        color={trace.statusColor}
                        label={trace.statusLabel}
                        data-testid={`trace-status-${idx}`}
                      />
                    </TableCell>
                    <TableCell
                      sx={{ fontFamily: MONO, fontSize: 11 }}
                      data-testid={`trace-revision-${idx}`}
                    >
                      {trace.revision ?? "—"}
                    </TableCell>
                    <TableCell
                      sx={{
                        fontFamily: MONO,
                        fontSize: 11,
                        fontVariantNumeric: "tabular-nums",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {formatTraceLatency(trace.latencyMs)}
                    </TableCell>
                    <TableCell sx={{ fontFamily: MONO, fontSize: 11 }}>
                      {traceHref ? (
                        <Link
                          component={RouterLink}
                          to={traceHref}
                          underline="hover"
                          data-testid={`trace-row-link-${idx}`}
                        >
                          {trace.label}
                        </Link>
                      ) : (
                        trace.label
                      )}
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </Box>
    </Box>
  );
}

DeploymentTracesPane.propTypes = {
  deployment: PropTypes.object.isRequired,
};

export function DeploymentEnvSecretsPane({ deployment, plan }) {
  const api = useDeploymentsApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const workspacePlan = useDeploymentPlan(
    plan || deployment?.plan || deployment?.planTier,
  );

  const [refreshedDeployment, setRefreshedDeployment] = useState(null);
  useEffect(() => {
    setRefreshedDeployment(null);
  }, [deployment]);
  const effectiveDeployment = refreshedDeployment ?? deployment;

  const scaleContract = useMemo(
    () => readScaleContract(effectiveDeployment),
    [effectiveDeployment],
  );
  const savedScaling = useMemo(
    () => normalizeScaling(scaleContract ?? {}),
    [scaleContract],
  );
  const savedTracing = useMemo(
    () =>
      normalizeTracing(
        effectiveDeployment.tracing,
        effectiveDeployment.observe,
      ),
    [effectiveDeployment.observe, effectiveDeployment.tracing],
  );

  const [scalingDraft, setScalingDraft] = useState(savedScaling);
  const [scalingSaving, setScalingSaving] = useState(false);
  const [scalingNotice, setScalingNotice] = useState("");
  const [scalingError, setScalingError] = useState(null);
  const scalingIntentRef = useRef({ fingerprint: null, key: null });

  const [tracingDraft, setTracingDraft] = useState(savedTracing);
  const [tracingSaving, setTracingSaving] = useState(false);
  const [tracingNotice, setTracingNotice] = useState("");
  const [tracingError, setTracingError] = useState("");

  useEffect(() => {
    setScalingDraft(savedScaling);
  }, [savedScaling]);

  useEffect(() => {
    setTracingDraft(savedTracing);
  }, [savedTracing]);

  const scalingDirty =
    Boolean(scaleContract) &&
    (scalingDraft.minReplicas !== savedScaling.minReplicas ||
      scalingDraft.maxReplicas !== savedScaling.maxReplicas);
  const tracingDirty =
    JSON.stringify(normalizeTracing(tracingDraft)) !==
    JSON.stringify(savedTracing);

  const handleSaveScaling = async (nextScaling) => {
    if (!scaleContract) return;
    const payload = {
      min: nextScaling.minReplicas,
      max: nextScaling.maxReplicas,
      expectedGeneration: scaleContract.generation,
    };
    const fingerprint = JSON.stringify(payload);
    if (scalingIntentRef.current.fingerprint !== fingerprint) {
      scalingIntentRef.current = {
        fingerprint,
        key: newIdempotencyKey("scaling"),
      };
    }
    setScalingSaving(true);
    setScalingError(null);
    setScalingNotice("");
    try {
      const updated = await api.updateScaling(
        effectiveDeployment.id,
        payload,
        { idempotencyKey: scalingIntentRef.current.key },
      );
      scalingIntentRef.current = { fingerprint: null, key: null };
      if (updated?.id) {
        queryClient.setQueryData(
          deploymentKeys.one(scope, effectiveDeployment.id),
          updated,
        );
        setRefreshedDeployment(updated);
      }
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: deploymentKeys.one(scope, effectiveDeployment.id),
        }),
        queryClient.invalidateQueries({ queryKey: deploymentKeys.list(scope) }),
      ]);
      setScalingNotice("Scaling settings saved.");
    } catch (err) {
      setScalingError(err);
    } finally {
      setScalingSaving(false);
    }
  };

  const handleRefreshScaling = async () => {
    scalingIntentRef.current = { fingerprint: null, key: null };
    setScalingError(null);
    setScalingNotice("");
    if (typeof api?.get === "function") {
      const fresh = await api.get(effectiveDeployment.id);
      if (fresh?.id) {
        queryClient.setQueryData(
          deploymentKeys.one(scope, effectiveDeployment.id),
          fresh,
        );
        setRefreshedDeployment(fresh);
      }
    }
    await queryClient.refetchQueries({
      queryKey: deploymentKeys.one(scope, effectiveDeployment.id),
    });
  };

  const handleSaveTracing = async (nextTracing) => {
    setTracingSaving(true);
    setTracingError("");
    setTracingNotice("");
    try {
      const updated = await api.updateTracing(effectiveDeployment.id, nextTracing);
      if (updated?.id) {
        queryClient.setQueryData(
          deploymentKeys.one(scope, effectiveDeployment.id),
          updated,
        );
        setRefreshedDeployment(updated);
      }
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: deploymentKeys.one(scope, effectiveDeployment.id),
        }),
        queryClient.invalidateQueries({ queryKey: deploymentKeys.list(scope) }),
      ]);
      setTracingNotice(
        nextTracing.enabled
          ? `Observe tracing saved → ${nextTracing.projectName || nextTracing.projectId}.`
          : "Observe tracing turned off ($0 zero-retention).",
      );
    } catch (err) {
      setTracingError(err?.message || "Failed to save tracing settings.");
    } finally {
      setTracingSaving(false);
    }
  };

  const envSource =
    effectiveDeployment.env && typeof effectiveDeployment.env === "object"
      ? effectiveDeployment.env
      : {};
  const envPairs = Object.entries(envSource);
  const injectedOtlp = autoInjectedOtlpVars(savedTracing);
  const activeRevisionRecord =
    (effectiveDeployment.revisions || []).find(
      (rev) =>
        rev.revision ===
        (effectiveDeployment.liveRevision ?? effectiveDeployment.revision),
    ) ?? null;
  const rawSecretRefs = Array.isArray(effectiveDeployment.secretRefs)
    ? effectiveDeployment.secretRefs
    : Array.isArray(activeRevisionRecord?.secretRefs)
      ? activeRevisionRecord.secretRefs
      : [];
  const secrets = rawSecretRefs.filter(Boolean);
  const vaultQuery = useSecrets(
    secrets.length > 0 && typeof api?.credentials === "function",
  );
  const hasVaultSnapshot =
    vaultQuery.isSuccess && Array.isArray(vaultQuery.data);

  const handleSettingsUpdated = async (updated) => {
    if (updated?.id) {
      queryClient.setQueryData(
        deploymentKeys.one(scope, effectiveDeployment.id),
        updated,
      );
      setRefreshedDeployment(updated);
    }
    await Promise.all([
      queryClient.invalidateQueries({
        queryKey: deploymentKeys.one(scope, effectiveDeployment.id),
      }),
      queryClient.invalidateQueries({ queryKey: deploymentKeys.list(scope) }),
    ]);
  };

  return (
    <Box
      data-testid="deployment-env-pane"
      sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}
    >
      <DeploymentSettingsSections
        deployment={effectiveDeployment}
        onUpdated={handleSettingsUpdated}
      >
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>
          {/* Live-editable Scaling & Observe Tracing cards */}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", lg: "1fr 1fr" },
          gap: 2,
          alignItems: "start",
        }}
      >
        <ScalingControlsSection
          value={scalingDraft}
          plan={workspacePlan}
          grandfatheredMaxReplicas={
            scaleContract ? savedScaling.maxReplicas : undefined
          }
          onChange={setScalingDraft}
          onSave={handleSaveScaling}
          saving={scalingSaving}
          dirty={scalingDirty}
          saveDisabled={!scaleContract}
          scaleMissing={!scaleContract}
          savedNotice={scalingNotice}
          saveConflict={isConflict(scalingError, "scaling")}
          saveError={
            scalingError
              ? isConflict(scalingError, "scaling")
                ? SCALE_CONFLICT_COPY
                : scalingError?.message || "Failed to save scaling settings."
              : ""
          }
          onRefresh={handleRefreshScaling}
          editableReplicaPolicy={false}
          testId="settings-scaling-card"
        />
        <ObserveTracingSection
          value={tracingDraft}
          onChange={setTracingDraft}
          deploymentName={effectiveDeployment.name}
          onSave={handleSaveTracing}
          saving={tracingSaving}
          dirty={tracingDirty}
          savedNotice={tracingNotice}
          saveError={tracingError}
          testId="settings-tracing-card"
        />
      </Box>

      {/* Environment Variables & Bound Vault Secrets */}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" },
          gap: 2,
        }}
      >
        <Box
          sx={{
            p: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1.5,
            bgcolor: "background.paper",
          }}
        >
          <Typography typography="s1" fontWeight={600} sx={{ mb: 1.5 }}>
            Environment Variables
          </Typography>
          {envPairs.length === 0 && injectedOtlp.length === 0 ? (
            <Typography typography="s2" color="text.secondary" data-testid="env-empty-state">
              No environment variables configured.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {envPairs.map(([k, v]) => (
                <Box
                  key={k}
                  sx={{
                    display: "flex",
                    justifyContent: "space-between",
                    gap: 2,
                    py: 0.75,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Typography typography="s2" sx={{ fontFamily: MONO, fontWeight: 600 }}>
                    {k}
                  </Typography>
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    sx={{ fontFamily: MONO, overflowWrap: "anywhere" }}
                  >
                    {String(v)}
                  </Typography>
                </Box>
              ))}
              {injectedOtlp.map((v) => (
                <Box
                  key={v.key}
                  sx={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    gap: 2,
                    py: 0.75,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
                    <Typography typography="s2" sx={{ fontFamily: MONO, fontWeight: 600 }}>
                      {v.key}
                    </Typography>
                    <Chip size="small" label="Auto-injected" variant="outlined" />
                  </Box>
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    sx={{ fontFamily: MONO, overflowWrap: "anywhere" }}
                  >
                    {v.value}
                  </Typography>
                </Box>
              ))}
            </Box>
          )}
        </Box>

        <Box
          sx={{
            p: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1.5,
            bgcolor: "background.paper",
          }}
        >
          <Typography typography="s1" fontWeight={600} sx={{ mb: 1.5 }}>
            Bound Vault Secrets
          </Typography>
          <Typography typography="s3" color="text.secondary" sx={{ mb: 1.5 }}>
            Injected at container boot from the encrypted Workspace Vault (values never leave the
            deployment service).
          </Typography>
          {vaultQuery.isError && secrets.length > 0 && (
            <Box sx={{ mb: 1.5 }}>
              <Alert severity="warning" data-testid="secrets-vault-error">
                Could not verify secret references against the workspace vault.
              </Alert>
            </Box>
          )}
          {secrets.length === 0 ? (
            <Typography typography="s2" color="text.secondary" data-testid="secrets-empty-state">
              No vault secrets bound to this deployment.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {secrets.map((name) => {
                const isMissing = hasVaultSnapshot && !vaultQuery.activeNames.has(name);
                const isPresent = hasVaultSnapshot && vaultQuery.activeNames.has(name);
                return (
                  <Box
                    key={name}
                    data-testid={`bound-secret-${name}`}
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 1,
                      px: 1.25,
                      py: 0.875,
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: 1,
                    }}
                  >
                    <Typography typography="s2" sx={{ fontFamily: MONO, fontWeight: 600 }}>
                      {name}
                    </Typography>
                    {isMissing ? (
                      <Chip
                        size="small"
                        color="warning"
                        variant="outlined"
                        label="Missing from vault"
                        data-testid={`secret-missing-${name}`}
                      />
                    ) : isPresent ? (
                      <Chip
                        size="small"
                        variant="outlined"
                        label="In vault"
                        data-testid={`secret-in-vault-${name}`}
                      />
                    ) : null}
                  </Box>
                );
              })}
            </Box>
          )}
        </Box>
      </Box>
        </Box>
      </DeploymentSettingsSections>
    </Box>
  );
}

DeploymentEnvSecretsPane.propTypes = {
  deployment: PropTypes.object.isRequired,
  plan: PropTypes.string,
};
