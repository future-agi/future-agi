/* eslint-disable react/prop-types */
import EmptyState from "src/components/empty-state";
import React, { useState } from "react";
import {
  Box,
  Typography,
  Stack,
  Button,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Skeleton,
  Collapse,
} from "@mui/material";
import Section from "src/components/section";
import PageHeader from "src/components/page-header";
import MetricStrip from "src/components/metric-strip";
import { CustomTabs } from "src/components/tabs/tabs";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import PageErrorState from "../components/PageErrorState";
import EventTime from "../components/EventTime";

import {
  useExperimentDetail,
  useExperimentStats,
  useShadowResults,
  usePauseExperiment,
  useResumeExperiment,
  useCompleteExperiment,
  useDeleteExperiment,
} from "./hooks/useExperiments";
import SideBySideViewer from "./SideBySideViewer";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { GATEWAY_MONO } from "../utils/fonts";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { statusColors } from "src/utils/runStatus";

const TAB_LABELS = ["Overview", "Results", "Configuration"];

const ExperimentDetailSection = ({ experimentId, onBack }) => {
  const [activeTab, setActiveTab] = useState(0);
  const {
    data: experiment,
    isLoading,
    error,
    refetch,
  } = useExperimentDetail(experimentId);

  const pauseMutation = usePauseExperiment();
  const resumeMutation = useResumeExperiment();
  const completeMutation = useCompleteExperiment();
  const deleteMutation = useDeleteExperiment();
  // Every shadow-experiment write is Owner or Admin only (useGatewayAdmin).
  const { canEdit } = useGatewayAdmin();

  const handlePause = () => {
    pauseMutation.mutate(experimentId, {
      onSuccess: () =>
        enqueueSnackbar("Experiment paused", { variant: "success" }),
      onError: () => enqueueSnackbar("Failed to pause", { variant: "error" }),
    });
  };

  const handleResume = () => {
    resumeMutation.mutate(experimentId, {
      onSuccess: () =>
        enqueueSnackbar("Experiment resumed", { variant: "success" }),
      onError: () => enqueueSnackbar("Failed to resume", { variant: "error" }),
    });
  };

  const handleComplete = () => {
    if (
      !window.confirm(
        "Complete this experiment? No more shadow results will be collected.",
      )
    )
      return;
    completeMutation.mutate(experimentId, {
      onSuccess: () =>
        enqueueSnackbar("Experiment completed", { variant: "success" }),
      onError: () =>
        enqueueSnackbar("Failed to complete", { variant: "error" }),
    });
  };

  const handleDelete = () => {
    if (!window.confirm("Delete this experiment and all its results?")) return;
    deleteMutation.mutate(experimentId, {
      onSuccess: () => {
        enqueueSnackbar("Experiment deleted", { variant: "success" });
        onBack();
      },
      onError: () => enqueueSnackbar("Failed to delete", { variant: "error" }),
    });
  };

  if (isLoading) {
    return (
      <Box p={3}>
        <Skeleton width={120} height={32} sx={{ mb: 2 }} />
        <Skeleton width={300} height={40} sx={{ mb: 1 }} />
        <Skeleton width={200} height={24} sx={{ mb: 3 }} />
        <Stack direction="row" spacing={2} mb={3}>
          {[...Array(4)].map((_, i) => (
            <Skeleton key={i} variant="rounded" width={180} height={100} />
          ))}
        </Stack>
      </Box>
    );
  }

  if (error) {
    return (
      <Box p={3}>
        <PageErrorState
          message={`Failed to load experiment: ${error.message}`}
          onRetry={refetch}
        />
      </Box>
    );
  }

  if (!experiment) return null;

  const status = experiment.status;
  const sourceModel = experiment.source_model;
  const shadowModel = experiment.shadow_model;

  return (
    <Box p={3}>
      {/* Back button */}
      <Button
        variant="outlined"
        startIcon={<Iconify icon="solar:arrow-left-linear" />}
        onClick={onBack}
        sx={{ mb: 2 }}
        size="small"
      >
        Back to Experiments
      </Button>

      <PageHeader
        title={experiment.name}
        badge={<StatusBadge status={status} />}
        description={
          <>
            {experiment.description && (
              <>
                {experiment.description}
                <br />
              </>
            )}
            {sourceModel} &rarr; {shadowModel}
            {" \u2022 "}
            Sample rate: {Math.round(Number(experiment.sample_rate || 0) * 100)}
            %
          </>
        }
        actions={
          <>
            {status === "active" && (
              <>
                <GatewayAdminOnly allowed={canEdit}>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={handlePause}
                    disabled={!canEdit}
                  >
                    Pause
                  </Button>
                </GatewayAdminOnly>
                <GatewayAdminOnly allowed={canEdit}>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={handleComplete}
                    disabled={!canEdit}
                  >
                    Complete
                  </Button>
                </GatewayAdminOnly>
              </>
            )}
            {status === "paused" && (
              <>
                <GatewayAdminOnly allowed={canEdit}>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={handleResume}
                    disabled={!canEdit}
                  >
                    Resume
                  </Button>
                </GatewayAdminOnly>
                <GatewayAdminOnly allowed={canEdit}>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={handleComplete}
                    disabled={!canEdit}
                  >
                    Complete
                  </Button>
                </GatewayAdminOnly>
              </>
            )}
            <GatewayAdminOnly allowed={canEdit}>
              <Button
                size="small"
                variant="outlined"
                color="error"
                onClick={handleDelete}
                disabled={!canEdit}
              >
                Delete
              </Button>
            </GatewayAdminOnly>
          </>
        }
      />

      {/* Tabs */}
      <CustomTabs
        value={activeTab}
        onChange={(_, val) => setActiveTab(val)}
        sx={{
          boxShadow: "none",
          mb: 3,
          borderBottom: 1,
          borderColor: "divider",
        }}
      >
        {TAB_LABELS.map((label) => (
          <Tab key={label} label={label} />
        ))}
      </CustomTabs>

      {activeTab === 0 && (
        <OverviewTab experimentId={experimentId} experiment={experiment} />
      )}
      {activeTab === 1 && (
        <ResultsTab experimentId={experimentId} experiment={experiment} />
      )}
      {activeTab === 2 && <ConfigurationTab experiment={experiment} />}
    </Box>
  );
};

// ── Overview Tab ─────────────────────────────────────────────

const OverviewTab = ({ experimentId, experiment }) => {
  const { data: stats, isLoading } = useExperimentStats(experimentId);
  const sourceModel = experiment.source_model;
  const shadowModel = experiment.shadow_model;

  if (isLoading) {
    return (
      <Stack direction="row" spacing={2} mb={3}>
        {[...Array(4)].map((_, i) => (
          <Skeleton key={i} variant="rounded" width={180} height={100} />
        ))}
      </Stack>
    );
  }

  if (!stats) return null;

  const summaryCards = [
    {
      label: "Total Comparisons",
      value: Number(stats.total_comparisons || 0).toLocaleString(),
    },
    {
      label: "Latency Delta",
      value: `${Number(stats.latency_delta_pct || 0).toFixed(1)}%`,
      delta: Number(stats.latency_delta_pct || 0),
    },
    {
      label: "Token Delta",
      value: `${Number(stats.token_delta_pct || 0).toFixed(1)}%`,
      delta: Number(stats.token_delta_pct || 0),
    },
    {
      label: "Shadow Error Rate",
      value: `${Number(stats.shadow_error_rate || 0).toFixed(2)}%`,
      delta: Number(stats.shadow_error_rate || 0),
      invertColor: true,
    },
  ];

  const metricsRows = [
    {
      metric: "Avg Latency (ms)",
      prod: Number(stats.avg_source_latency_ms || 0).toFixed(1),
      shadow: Number(stats.avg_shadow_latency_ms || 0).toFixed(1),
      delta: stats.latency_delta_pct,
    },
    {
      metric: "Avg Tokens",
      prod: Number(stats.avg_source_tokens || 0).toFixed(1),
      shadow: Number(stats.avg_shadow_tokens || 0).toFixed(1),
      delta: stats.token_delta_pct,
    },
    {
      metric: "Total Tokens",
      prod: Number(stats.total_source_tokens || 0).toLocaleString(),
      shadow: Number(stats.total_shadow_tokens || 0).toLocaleString(),
      delta: null,
    },
    {
      metric: "Error Count",
      prod: stats.source_error_count || 0,
      shadow: stats.shadow_error_count || 0,
      delta: null,
    },
    {
      metric: "Error Rate",
      prod: `${Number(stats.source_error_rate || 0).toFixed(2)}%`,
      shadow: `${Number(stats.shadow_error_rate || 0).toFixed(2)}%`,
      delta: null,
    },
  ];

  return (
    <Box>
      <MetricStrip
        sx={{ mb: 4 }}
        items={summaryCards.map((card) => {
          const d = card.delta;
          const moved = d != null && d !== 0;
          const up = d > 0;
          return {
            label: card.label,
            value: card.value,
            ...(moved && {
              change: up ? "\u25B2" : "\u25BC",
              trend: up ? "worse" : "better",
            }),
          };
        })}
      />

      {/* Metrics comparison table */}
      <Typography variant="subtitle1" fontWeight={600} mb={2}>
        Metrics Comparison
      </Typography>
      <TableContainer>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Metric</TableCell>
              <TableCell>Production ({sourceModel})</TableCell>
              <TableCell>Shadow ({shadowModel})</TableCell>
              <TableCell>Delta</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {metricsRows.map((row) => (
              <TableRow key={row.metric}>
                <TableCell>{row.metric}</TableCell>
                <TableCell>{row.prod}</TableCell>
                <TableCell>{row.shadow}</TableCell>
                <TableCell>
                  {row.delta != null ? (
                    <DeltaText value={Number(row.delta)} />
                  ) : (
                    "\u2014"
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>

      <Typography
        variant="caption"
        color="text.secondary"
        mt={2}
        display="block"
      >
        {"\u25BC"} = shadow is better (green) &nbsp; {"\u25B2"} = shadow is
        worse (red)
      </Typography>
    </Box>
  );
};

// ── Results Tab ──────────────────────────────────────────────

const ResultsTab = ({ experimentId, experiment }) => {
  const [page, setPage] = useState(1);
  const [expandedId, setExpandedId] = useState(null);
  const pageSize = 20;

  const { data, isLoading } = useShadowResults({
    experiment: experimentId,
    page,
    page_size: pageSize,
  });

  const results = data?.results || data || [];
  const totalCount = data?.count || results.length;

  if (isLoading) {
    return (
      <Box>
        {[...Array(6)].map((_, i) => (
          <Skeleton key={i} width="100%" height={40} sx={{ mb: 0.5 }} />
        ))}
      </Box>
    );
  }

  if (results.length === 0) {
    return (
      <EmptyState
        icon="solar:table-linear"
        title="No shadow results yet"
        description="Results will appear here once the gateway starts mirroring traffic."
        sx={{ pt: 6, pb: 6 }}
      />
    );
  }

  const totalPages = Math.ceil(totalCount / pageSize);

  return (
    <Box>
      <Stack direction="row" justifyContent="space-between" mb={2}>
        <Typography variant="subtitle1" fontWeight={600}>
          Shadow Results
        </Typography>
        <Typography variant="body2" color="text.secondary">
          {Number(totalCount).toLocaleString()} total
        </Typography>
      </Stack>

      <TableContainer>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell width={30} />
              <TableCell>Time</TableCell>
              <TableCell>Prod Latency</TableCell>
              <TableCell>Shadow Latency</TableCell>
              <TableCell>Prod Tokens</TableCell>
              <TableCell>Shadow Tokens</TableCell>
              <TableCell>Status</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {results.map((r) => {
              const id = r.id;
              const isExpanded = expandedId === id;
              const sourceOk = Number(r.source_status_code || 200) === 200;
              const shadowOk =
                Number(r.shadow_status_code || 0) === 200 && !r.shadow_error;
              return (
                <React.Fragment key={id}>
                  <TableRow
                    hover
                    sx={{ cursor: "pointer" }}
                    onClick={() => setExpandedId(isExpanded ? null : id)}
                  >
                    <TableCell>
                      <Iconify
                        icon={
                          isExpanded
                            ? "solar:alt-arrow-down-linear"
                            : "solar:alt-arrow-right-linear"
                        }
                        width={18}
                      />
                    </TableCell>
                    <TableCell>
                      <Typography
                        variant="body2"
                        sx={{ fontFamily: GATEWAY_MONO, fontSize: "11px" }}
                      >
                        <EventTime value={r.created_at} />
                      </Typography>
                    </TableCell>
                    <TableCell sx={{ fontVariantNumeric: "tabular-nums" }}>
                      {Number(r.source_latency_ms || 0).toLocaleString()}
                      ms
                    </TableCell>
                    <TableCell sx={{ fontVariantNumeric: "tabular-nums" }}>
                      {Number(r.shadow_latency_ms || 0).toLocaleString()}
                      ms
                    </TableCell>
                    <TableCell sx={{ fontVariantNumeric: "tabular-nums" }}>
                      {Number(r.source_tokens || 0).toLocaleString()}
                    </TableCell>
                    <TableCell sx={{ fontVariantNumeric: "tabular-nums" }}>
                      {Number(r.shadow_tokens || 0).toLocaleString()}
                    </TableCell>
                    <TableCell>
                      <Stack direction="row" spacing={0.5}>
                        <StatusDot ok={sourceOk} />
                        <StatusDot ok={shadowOk} />
                      </Stack>
                    </TableCell>
                  </TableRow>
                  <TableRow>
                    <TableCell
                      colSpan={7}
                      sx={{ p: 0, border: isExpanded ? undefined : "none" }}
                    >
                      <Collapse in={isExpanded} unmountOnExit>
                        <Box sx={{ p: 2, bgcolor: "background.neutral" }}>
                          <SideBySideViewer
                            result={r}
                            sourceModel={experiment.source_model}
                            shadowModel={experiment.shadow_model}
                          />
                        </Box>
                      </Collapse>
                    </TableCell>
                  </TableRow>
                </React.Fragment>
              );
            })}
          </TableBody>
        </Table>
      </TableContainer>

      {/* Pagination */}
      {totalPages > 1 && (
        <Stack
          direction="row"
          justifyContent="center"
          alignItems="center"
          spacing={2}
          mt={2}
        >
          <Button
            size="small"
            variant="outlined"
            disabled={page <= 1}
            onClick={() => setPage((p) => p - 1)}
          >
            Previous
          </Button>
          <Typography variant="body2">
            Page {page} of {totalPages}
          </Typography>
          <Button
            size="small"
            variant="outlined"
            disabled={page >= totalPages}
            onClick={() => setPage((p) => p + 1)}
          >
            Next
          </Button>
        </Stack>
      )}
    </Box>
  );
};

// ── Configuration Tab ────────────────────────────────────────

const ConfigurationTab = ({ experiment }) => {
  const fields = [
    { label: "Name", value: experiment.name },
    { label: "Description", value: experiment.description || "\u2014" },
    { label: "Status", value: experiment.status },
    {
      label: "Created",
      value: <EventTime value={experiment.created_at} />,
    },
    {
      label: "Production Model",
      value: experiment.source_model,
    },
    {
      label: "Shadow Model",
      value: experiment.shadow_model,
    },
    {
      label: "Shadow Provider",
      value: experiment.shadow_provider,
    },
    {
      label: "Sample Rate",
      value: `${Math.round(Number(experiment.sample_rate || 0) * 100)}%`,
    },
    {
      label: "Total Comparisons",
      value: Number(experiment.total_comparisons || 0).toLocaleString(),
    },
  ];

  return (
    <Section variant="panel">
      <Typography variant="subtitle1" fontWeight={600} mb={2}>
        Experiment Configuration
      </Typography>
      <Stack spacing={1.5}>
        {fields.map((f) => (
          <Stack key={f.label} direction="row" spacing={2}>
            <Typography
              variant="body2"
              color="text.secondary"
              sx={{ minWidth: 160 }}
            >
              {f.label}
              <span aria-hidden="true">:</span>
            </Typography>
            <Typography variant="body2">{f.value}</Typography>
          </Stack>
        ))}
      </Stack>
    </Section>
  );
};

// ── Helpers ──────────────────────────────────────────────────

const DeltaText = ({ value }) => {
  if (value === 0)
    return (
      <Box component="span" sx={{ color: "accent.neutral" }}>
        {"\u2014"}
      </Box>
    );
  const isImprovement = value < 0;
  const color = isImprovement ? "status.success.fg" : "status.danger.fg";
  const arrow = isImprovement ? "\u25BC" : "\u25B2";
  return (
    <Box component="span" sx={{ color, fontWeight: 500 }}>
      {arrow} {Math.abs(value).toFixed(1)}%
    </Box>
  );
};

const StatusDot = ({ ok }) => (
  <Box
    sx={{
      width: 8,
      height: 8,
      borderRadius: "50%",
      bgcolor: (t) => statusColors(t, ok ? "success" : "danger").solid,
      display: "inline-block",
      mt: 0.5,
    }}
  />
);

export default ExperimentDetailSection;
