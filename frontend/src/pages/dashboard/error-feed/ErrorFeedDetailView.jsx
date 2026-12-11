import React, { useEffect, useMemo, useState } from "react";
import {
  Box,
  Chip,
  IconButton,
  ListItemIcon,
  ListSubheader,
  Menu,
  MenuItem,
  Stack,
  Tab,
  Tabs,
  Tooltip,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import Iconify from "src/components/iconify";
import { ShareDialog } from "src/components/share-dialog";
import { copyToClipboard } from "src/utils/utils";
import { useSnackbar } from "src/components/snackbar";
import {
  useErrorFeedDetail,
  useErrorFeedRedirect,
  useExportErrorFeedTraces,
  useUpdateErrorFeedIssue,
} from "src/api/errorFeed/error-feed";
import IssueEpochAction from "./epoch/IssueEpochAction";
import IssueEpochStrip from "./epoch/IssueEpochStrip";
import RunEpochDrawer from "./epoch/RunEpochDrawer";
import EscalationReason from "./components/EscalationReason";
import ReopenedBanner from "./components/ReopenedBanner";
import ErrorMetadataPanel, {
  LinearTeamPicker,
} from "./components/ErrorMetadataPanel";
import OverviewTab from "./components/OverviewTab";
import TracesTab from "./components/TracesTab";
import TrendsTab from "./components/TrendsTab";
import ClusterHeadlineCard from "./components/ClusterHeadlineCard";
import AnalyzeTab from "./components/AnalyzeTab";
import { useSharedIssue } from "./sharedIssueContext";
import { useErrorFeedStore } from "./store";
import { useAnalyzeRunner } from "./useAnalyzeRunner";
import { downloadFile, tracesToCsv } from "./exportTracesCsv";
import { analysisToMarkdown, SAMPLE_TRACE_LIMIT } from "./issueAnalysis";
import {
  ERROR_FEED_DETAIL_TIMER,
  ERROR_FEED_TAB_TIMER,
} from "./errorFeedActionTimers";
import { endActionTimer, startActionTimer } from "src/utils/actionTimer";

// ── Detail page skeleton ─────────────────────────────────────────────────────
function DetailSkeleton() {
  const pulse = {
    bgcolor: "action.selected",
    borderRadius: "4px",
    animation: "pulse 1.4s ease-in-out infinite",
    "@keyframes pulse": { "0%,100%": { opacity: 1 }, "50%": { opacity: 0.4 } },
  };
  return (
    <Stack gap={2.5} p={2} flex={1}>
      <Stack gap={0.75}>
        <Box sx={{ ...pulse, height: 22, width: "55%" }} />
        <Box sx={{ ...pulse, height: 14, width: "30%" }} />
      </Stack>
      <Box sx={{ ...pulse, height: 100, width: "100%", borderRadius: 1 }} />
      <Box sx={{ ...pulse, height: 300, width: "100%", borderRadius: 1 }} />
    </Stack>
  );
}

// ── Tab label with optional badge ────────────────────────────────────────────
function TabLabel({ label, count, icon }) {
  return (
    <Stack direction="row" alignItems="center" gap={0.6}>
      {icon && <Iconify icon={icon} width={14} sx={{ opacity: 0.65 }} />}
      {label}
      {count != null && <Chip label={count} size="small" />}
    </Stack>
  );
}

TabLabel.propTypes = {
  label: PropTypes.string,
  count: PropTypes.number,
  icon: PropTypes.string,
};

// ── Tab definitions ──────────────────────────────────────────────────────────
const TABS = [
  { key: "overview", label: "Overview", icon: "solar:widget-4-linear" },
  { key: "traces", label: "Traces", icon: "solar:list-linear" },
  { key: "trends", label: "Trends", icon: "solar:graph-up-linear" },
  { key: "analyze", label: "Root cause", icon: "solar:magnifer-linear" },
];

// ── Main view ─────────────────────────────────────────────────────────────────
// The ⋯ menu's rows, as in the prototype: one line each, a quiet note on the
// right, and small section labels.
// Render with `disabled`: MenuList reads that prop off the element to skip it
// when choosing the item that gets initial focus.
function MenuSectionLabel({ children }) {
  return (
    <ListSubheader
      sx={{
        typography: "s3",
        fontWeight: 500,
        color: "text.tertiary",
        bgcolor: "transparent",
        lineHeight: "16px",
        px: 1.5,
        pt: 0.75,
        pb: 0.25,
      }}
    >
      {children}
    </ListSubheader>
  );
}
MenuSectionLabel.propTypes = {
  children: PropTypes.node,
  disabled: PropTypes.bool,
};

// `rest` carries the autoFocus/tabIndex that MenuList injects into its children.
function ActionItem({
  icon,
  label,
  ariaLabel,
  note,
  onClick,
  disabled,
  ...rest
}) {
  return (
    <MenuItem
      onClick={onClick}
      disabled={disabled}
      aria-label={ariaLabel || label}
      sx={{ gap: 1 }}
      {...rest}
    >
      <ListItemIcon sx={{ minWidth: 0, color: "text.secondary" }}>
        <Iconify icon={icon} width={16} sx={{ flexShrink: 0 }} />
      </ListItemIcon>
      <Typography sx={{ typography: "s2", flex: 1 }}>{label}</Typography>
      {note && (
        <Typography sx={{ typography: "s3", color: "text.tertiary", ml: 2 }}>
          {note}
        </Typography>
      )}
    </MenuItem>
  );
}
ActionItem.propTypes = {
  icon: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  ariaLabel: PropTypes.string,
  note: PropTypes.string,
  onClick: PropTypes.func,
  disabled: PropTypes.bool,
};

export default function ErrorFeedDetailView() {
  // On the public /shared/<token> page the issue arrives with the share and
  // the page is read-only: no fetches, no triage, no analysis runs.
  const shared = useSharedIssue();
  const { id: routeId } = useParams();
  const id = shared ? shared.issue?.row?.cluster_id : routeId;
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { activeTab, setActiveTab } = useErrorFeedStore();
  const [linearPickerOpen, setLinearPickerOpen] = useState(false);
  const [shareDialogOpen, setShareDialogOpen] = useState(false);
  const [clusterIdCopied, setClusterIdCopied] = useState(false);
  const [exportAnchor, setExportAnchor] = useState(null);
  const [moreAnchor, setMoreAnchor] = useState(null);
  const setAnalyzePendingStart = useErrorFeedStore(
    (s) => s.setAnalyzePendingStart,
  );
  const {
    data: redirect,
    isLoading: redirectLoading,
    isError: redirectError,
  } = useErrorFeedRedirect(shared ? null : id);
  const resolvedId = shared ? id : redirect?.resolved_cluster_id;
  useEffect(() => {
    if (!shared && resolvedId && resolvedId !== id) {
      navigate(`/dashboard/error-feed/${resolvedId}`, { replace: true });
    }
  }, [id, navigate, resolvedId, shared]);
  const { data: fetchedDetail, isLoading } = useErrorFeedDetail(id, {
    enabled: !shared && resolvedId === id,
    retry: false,
  });
  const detail = shared ? shared.issue : fetchedDetail;
  // Epoch on this issue: never on a shared page. Each part checks the org has Epoch
  // and reads the issue's epoch itself; the reads are shared.
  const [epochOpen, setEpochOpen] = useState(false);
  const openEpochParam = !shared && searchParams.get("openEpoch") === "1";
  useEffect(() => {
    if (!openEpochParam) return;
    setEpochOpen(true);
    const next = new URLSearchParams(searchParams);
    next.delete("openEpoch");
    setSearchParams(next, { replace: true });
  }, [openEpochParam, searchParams, setSearchParams]);
  const updateIssue = useUpdateErrorFeedIssue();
  const exportTraces = useExportErrorFeedTraces();
  const { enqueueSnackbar } = useSnackbar();

  const handleExportTraces = (clusterId) =>
    exportTraces.mutate(
      { clusterId },
      {
        onSuccess: (overview) => {
          const traces = overview?.representative_traces ?? [];
          if (!traces.length) {
            enqueueSnackbar("No traces to export", { variant: "info" });
            return;
          }
          downloadFile(
            tracesToCsv(traces),
            `error-feed-${clusterId}-traces.csv`,
            "text/csv;charset=utf-8",
          );
          const total = overview?.representative_total ?? traces.length;
          if (total > traces.length) {
            enqueueSnackbar(
              `Exported the latest ${traces.length} of ${total} traces`,
              { variant: "warning" },
            );
          } else {
            enqueueSnackbar(
              `Exported ${traces.length} trace${traces.length === 1 ? "" : "s"}`,
              { variant: "success" },
            );
          }
        },
        onError: () =>
          enqueueSnackbar("Failed to export traces", { variant: "error" }),
      },
    );

  // Built from the stored analysis and an Overview sample; no model call.
  const handleExportAnalysis = (issue) =>
    exportTraces.mutate(
      { clusterId: issue.cluster_id, repLimit: SAMPLE_TRACE_LIMIT },
      {
        onSuccess: (overview) => {
          downloadFile(
            analysisToMarkdown(issue, overview),
            `error-feed-${issue.cluster_id}-analysis.md`,
            "text/markdown;charset=utf-8",
          );
          enqueueSnackbar("Exported the analysis", { variant: "success" });
        },
        onError: () =>
          enqueueSnackbar("Failed to export the analysis", {
            variant: "error",
          }),
      },
    );

  const currentError = useMemo(() => {
    if (!detail?.row) return null;
    return {
      ...detail.row,
      description: detail.description,
      fix_hypothesis: detail.fix_hypothesis,
      falsifier: detail.falsifier,
      success_trace: detail.success_trace,
      representative_trace: detail.representative_trace,
      rca: detail.rca,
    };
  }, [detail]);

  // On a shared issue the runner only seeds the saved analysis for the Root
  // cause tab; it never opens Falcon or starts a run.
  useAnalyzeRunner(currentError?.cluster_id, currentError, {
    enabled: !shared,
  });

  const detailSettled =
    shared ||
    redirectError ||
    (!redirectLoading && resolvedId === id && !isLoading);
  useEffect(() => {
    if (detailSettled) {
      endActionTimer(ERROR_FEED_DETAIL_TIMER, redirectError ? "error" : "ok");
    }
  }, [detailSettled, redirectError]);

  if (!shared && (redirectLoading || (resolvedId === id && isLoading))) {
    return <DetailSkeleton />;
  }
  if (!shared && (redirectError || !redirect)) {
    return <Box p={3}>This group could not be found.</Box>;
  }
  if (resolvedId !== id) {
    return <DetailSkeleton />;
  }
  if (!currentError) {
    return <Box p={3}>This group could not be loaded.</Box>;
  }

  const tabIndex = TABS.findIndex((t) => t.key === activeTab);
  const safeTabIndex = tabIndex === -1 ? 0 : tabIndex;
  // Gate tab content on the tab KEY, not the numeric index — reordering TABS
  // must never silently swap which panel renders. `safeTabIndex` is only used
  // to drive the MUI <Tabs> indicator.
  const activeTabKey = TABS[safeTabIndex].key;

  const handleCopyClusterId = async () => {
    // Same inline feedback as the product's other copy buttons: the icon
    // turns into a check for a moment; only a failure gets a toast.
    if (!(await copyToClipboard(currentError.cluster_id))) {
      enqueueSnackbar("Couldn't copy the cluster ID", { variant: "error" });
      return;
    }
    setClusterIdCopied(true);
    setTimeout(() => setClusterIdCopied(false), 1500);
  };

  return (
    <Box
      sx={{
        display: "flex",
        flex: 1,
        height: "100%",
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      {/* ── Main column ── */}
      <Box
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          overflow: "hidden",
          minWidth: 0,
        }}
      >
        {/* ── Header ── */}
        <Box
          sx={{
            px: 2,
            pt: 1.5,
            pb: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
            bgcolor: "background.paper",
          }}
        >
          {/* Laid out like the prototype's issue header: "Error Feed / title"
              on one line, the issue's type under it. Status and severity live
              in the Triage panel and the trace count on the Traces tab, so
              they aren't repeated here. */}
          <Stack direction="row" alignItems="center" gap={2}>
            <Stack gap={0.5} flex={1} minWidth={0}>
              <Stack direction="row" alignItems="center" gap={1} minWidth={0}>
                {!shared && (
                  <Tooltip title="Back to Error Feed" arrow>
                    <IconButton
                      size="small"
                      aria-label="Back to Error Feed"
                      onClick={() => navigate("/dashboard/error-feed")}
                      sx={{ color: "text.secondary", ml: -0.5 }}
                    >
                      <Iconify icon="solar:arrow-left-linear" width={16} />
                    </IconButton>
                  </Tooltip>
                )}
                <Stack
                  direction="row"
                  alignItems="baseline"
                  gap={0.75}
                  minWidth={0}
                >
                  {/* Not a tab stop: the back arrow already goes here. */}
                  <Typography
                    component="span"
                    onClick={
                      shared
                        ? undefined
                        : () => navigate("/dashboard/error-feed")
                    }
                    sx={{
                      typography: "s1",
                      color: "text.secondary",
                      flexShrink: 0,
                      cursor: shared ? "default" : "pointer",
                      "&:hover": shared ? {} : { color: "text.primary" },
                    }}
                  >
                    Error Feed
                  </Typography>
                  <Typography
                    sx={{
                      typography: "s1",
                      color: "text.disabled",
                      flexShrink: 0,
                    }}
                  >
                    /
                  </Typography>
                  <Tooltip title={currentError.error.name} arrow>
                    <Typography
                      component="h1"
                      noWrap
                      sx={{
                        typography: "m1",
                        fontWeight: 600,
                        color: "text.primary",
                        minWidth: 0,
                      }}
                    >
                      {currentError.error.name}
                    </Typography>
                  </Tooltip>
                </Stack>
              </Stack>
              <Stack
                direction="row"
                alignItems="center"
                gap={1}
                minWidth={0}
                sx={{ pl: shared ? 0 : 4 }}
              >
                <Tooltip arrow title="Error type">
                  <Chip
                    size="small"
                    label={currentError.error.type
                      .replace(/Error$/, "")
                      .replace(/([A-Z])/g, " $1")
                      .trim()}
                    sx={{ flexShrink: 0 }}
                  />
                </Tooltip>
                {/* On the chip's line, not one of its own — the header stays two rows. */}
                <EscalationReason issue={currentError} inline />
              </Stack>
            </Stack>

            <Stack
              direction="row"
              alignItems="center"
              gap={0.75}
              flexShrink={0}
            >
              {/* Icon-only, to keep the header to two lines. */}
              <Tooltip
                title={clusterIdCopied ? "Copied" : "Copy cluster ID"}
                arrow
              >
                <IconButton
                  size="small"
                  aria-label={clusterIdCopied ? "Copied" : "Copy cluster ID"}
                  onClick={handleCopyClusterId}
                  sx={{ color: "text.secondary" }}
                >
                  <Iconify
                    icon={
                      clusterIdCopied
                        ? "solar:check-linear"
                        : "solar:copy-linear"
                    }
                    width={16}
                  />
                </IconButton>
              </Tooltip>
              {!shared && (
                <>
                  <Tooltip title="Share" arrow>
                    <IconButton
                      size="small"
                      aria-label="Share"
                      onClick={() => setShareDialogOpen(true)}
                      sx={{ color: "text.secondary" }}
                    >
                      <Iconify icon="solar:share-linear" width={16} />
                    </IconButton>
                  </Tooltip>
                  <Tooltip title="Export" arrow>
                    <span>
                      <IconButton
                        size="small"
                        aria-label="Export"
                        aria-haspopup="menu"
                        disabled={exportTraces.isPending}
                        onClick={(e) => setExportAnchor(e.currentTarget)}
                        sx={{ color: "text.secondary" }}
                      >
                        <Iconify
                          icon="solar:download-minimalistic-linear"
                          width={16}
                        />
                      </IconButton>
                    </span>
                  </Tooltip>
                  <Menu
                    anchorEl={exportAnchor}
                    open={Boolean(exportAnchor)}
                    onClose={() => setExportAnchor(null)}
                    anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                    transformOrigin={{ vertical: "top", horizontal: "right" }}
                    slotProps={{ paper: { sx: { minWidth: 220, mt: 0.5 } } }}
                  >
                    <MenuSectionLabel disabled>Export</MenuSectionLabel>
                    <ActionItem
                      icon="solar:document-text-linear"
                      label="Traces"
                      note="CSV"
                      disabled={!currentError.trace_count}
                      onClick={() => {
                        setExportAnchor(null);
                        handleExportTraces(currentError.cluster_id);
                      }}
                    />
                    <ActionItem
                      icon="solar:clipboard-text-linear"
                      label="Analysis"
                      note="Markdown"
                      onClick={() => {
                        setExportAnchor(null);
                        handleExportAnalysis(currentError);
                      }}
                    />
                  </Menu>
                  <Tooltip title="More actions" arrow>
                    <IconButton
                      size="small"
                      aria-label="More actions"
                      aria-haspopup="menu"
                      onClick={(e) => setMoreAnchor(e.currentTarget)}
                      sx={{ color: "text.secondary" }}
                    >
                      <Iconify icon="solar:menu-dots-bold" width={18} />
                    </IconButton>
                  </Tooltip>
                  <Menu
                    anchorEl={moreAnchor}
                    open={Boolean(moreAnchor)}
                    onClose={() => setMoreAnchor(null)}
                    anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                    transformOrigin={{ vertical: "top", horizontal: "right" }}
                    slotProps={{ paper: { sx: { minWidth: 220, mt: 0.5 } } }}
                  >
                    <MenuSectionLabel disabled>Status</MenuSectionLabel>
                    {[
                      ["resolved", "Resolve", "solar:check-linear"],
                      [
                        "acknowledged",
                        "Acknowledge",
                        "solar:check-circle-linear",
                      ],
                      [
                        "for_review",
                        "Move to review",
                        "solar:eye-closed-linear",
                      ],
                    ].map(([status, label, icon]) => (
                      <ActionItem
                        key={status}
                        icon={icon}
                        label={label}
                        disabled={updateIssue.isPending}
                        onClick={() => {
                          setMoreAnchor(null);
                          updateIssue.mutate({
                            clusterId: currentError.cluster_id,
                            status,
                          });
                        }}
                      />
                    ))}
                  </Menu>
                </>
              )}
              {!shared && currentError.status !== "reopened" && (
                <IssueEpochAction
                  clusterId={currentError.cluster_id}
                  projectId={currentError.project_id}
                  onOpenDrawer={() => setEpochOpen(true)}
                />
              )}
            </Stack>
          </Stack>
        </Box>

        {!shared && (
          <IssueEpochStrip
            clusterId={currentError.cluster_id}
            projectId={currentError.project_id}
            projectName={currentError.project || currentError.project_name}
            onRunAgain={() => setEpochOpen(true)}
          />
        )}
        <ReopenedBanner
          issue={currentError}
          readOnly={Boolean(shared)}
          onFixAgain={shared ? undefined : () => setEpochOpen(true)}
        />

        {/* ── Tab bar ── */}
        <Box
          sx={{
            borderBottom: "1px solid",
            borderColor: "divider",
            px: 1.5,
            flexShrink: 0,
            bgcolor: "background.paper",
          }}
        >
          <Tabs
            sx={{ boxShadow: "none" }}
            value={safeTabIndex}
            onChange={(_, v) => {
              if (TABS[v].key !== activeTabKey) {
                startActionTimer(ERROR_FEED_TAB_TIMER, { tab: TABS[v].key });
              }
              setActiveTab(TABS[v].key);
            }}
          >
            {TABS.map((tab) => (
              <Tab
                key={tab.key}
                label={
                  <TabLabel
                    label={tab.label}
                    icon={tab.icon}
                    count={
                      tab.key === "traces"
                        ? currentError?.trace_count
                        : undefined
                    }
                  />
                }
              />
            ))}
          </Tabs>
        </Box>

        {/* ── Tab content ── */}
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
          }}
        >
          {activeTabKey === "analyze" ? (
            <Box
              sx={{
                flex: 1,
                minHeight: 0,
                p: 2,
                display: "flex",
                flexDirection: "column",
              }}
            >
              <AnalyzeTab error={currentError} />
            </Box>
          ) : (
            <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto" }}>
              <Box sx={{ p: 2 }}>
                {activeTabKey === "overview" && (
                  <Box sx={{ mb: 2 }}>
                    <ClusterHeadlineCard
                      error={currentError}
                      onOpenAnalyze={() => setActiveTab("analyze")}
                      onStartAnalysis={() => {
                        setAnalyzePendingStart(currentError.cluster_id, true);
                        setActiveTab("analyze");
                      }}
                      onCreateLinear={() => setLinearPickerOpen(true)}
                    />
                  </Box>
                )}
                {activeTabKey === "overview" && (
                  <OverviewTab _error={currentError} />
                )}
                {activeTabKey === "traces" && (
                  <TracesTab error={currentError} />
                )}
                {activeTabKey === "trends" && (
                  <TrendsTab error={currentError} />
                )}
              </Box>
            </Box>
          )}
        </Box>
      </Box>

      {/* ── Right sidebar ── */}
      <ErrorMetadataPanel error={currentError} />

      {!shared && (
        <>
          <LinearTeamPicker
            open={linearPickerOpen}
            onClose={() => setLinearPickerOpen(false)}
            clusterId={currentError?.cluster_id}
            traceId={null}
          />
          <ShareDialog
            open={shareDialogOpen}
            onClose={() => setShareDialogOpen(false)}
            resourceType="error_feed_issue"
            resourceId={currentError.cluster_id}
          />
          <RunEpochDrawer
            open={epochOpen}
            onClose={() => setEpochOpen(false)}
            clusterId={currentError.cluster_id}
            projectId={currentError.project_id}
            issueTitle={currentError.error?.name}
            traceCount={currentError.trace_count}
          />
        </>
      )}
    </Box>
  );
}
