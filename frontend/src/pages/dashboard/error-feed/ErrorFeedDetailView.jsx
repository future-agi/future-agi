import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  alpha,
  Box,
  Button,
  Chip,
  IconButton,
  ListItemIcon,
  ListSubheader,
  Menu,
  MenuItem,
  Popover,
  Stack,
  Tab,
  Tabs,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import PropTypes from "prop-types";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import Iconify from "src/components/iconify";
import { ShareDialog } from "src/components/share-dialog";
import { copyToClipboard } from "src/utils/utils";
import { useSnackbar } from "src/components/snackbar";
import {
  useErrorFeedDetail,
  useErrorFeedList,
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
import AnalyzeTab from "./components/AnalyzeTab";
import { useSharedIssue } from "./sharedIssueContext";
import { useErrorFeedApiParams, useErrorFeedStore } from "./store";
import { useAnalyzeRunner } from "./useAnalyzeRunner";
import { errorTypeLabel } from "./errorTypeLabel";
import { downloadFile, tracesToCsv } from "./exportTracesCsv";
import { analysisToMarkdown, SAMPLE_TRACE_LIMIT } from "./issueAnalysis";
import {
  ERROR_FEED_DETAIL_TIMER,
  ERROR_FEED_TAB_TIMER,
} from "./errorFeedActionTimers";
import { endActionTimer, startActionTimer } from "src/utils/actionTimer";
import { useCanTriageErrorFeed } from "src/utils/errorFeedPermissions";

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
      {icon && <Iconify icon={icon} width={13} sx={{ opacity: 0.65 }} />}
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
// MenuList skips it when choosing the item that gets initial focus
// (muiSkipListHighlight, set below).
function MenuSectionLabel({ children }) {
  return (
    <ListSubheader
      sx={{
        typography: "s3",
        fontWeight: 500,
        color: "text.tertiary",
        bgcolor: "transparent",
        lineHeight: "14px",
        px: 1.5,
        pt: 0.75,
        pb: 0.25,
      }}
    >
      {children}
    </ListSubheader>
  );
}
MenuSectionLabel.muiSkipListHighlight = true;
MenuSectionLabel.propTypes = {
  children: PropTypes.node,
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
        <Iconify icon={icon} width={14} sx={{ flexShrink: 0 }} />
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

export const NAV_WINDOW_SIZE = 200;

export function computeNavWindowOffset(
  listOffset,
  windowSize = NAV_WINDOW_SIZE,
) {
  const safeOffset = Number.isFinite(listOffset)
    ? Math.max(0, Math.floor(listOffset))
    : 0;
  return Math.max(0, safeOffset - Math.floor(windowSize / 2));
}

// The right panel's hidden/shown choice, kept across issues and reloads.
const PANEL_HIDDEN_KEY = "error-feed:side-panel-hidden";

function readPanelHidden() {
  try {
    return window.localStorage.getItem(PANEL_HIDDEN_KEY) === "1";
  } catch {
    return false;
  }
}

export default function ErrorFeedDetailView() {
  const theme = useTheme();
  const [panelHidden, setPanelHiddenState] = useState(readPanelHidden);
  // The Show/Hide button that replaces the pressed one takes keyboard focus.
  const showPanelButtonRef = useRef(null);
  const hidePanelButtonRef = useRef(null);
  const focusPanelToggle = useRef(false);
  useEffect(() => {
    if (!focusPanelToggle.current) return;
    focusPanelToggle.current = false;
    (panelHidden ? showPanelButtonRef : hidePanelButtonRef).current?.focus();
  }, [panelHidden]);
  const setPanelHidden = useCallback((hidden) => {
    focusPanelToggle.current = true;
    setPanelHiddenState(hidden);
    try {
      if (hidden) window.localStorage.setItem(PANEL_HIDDEN_KEY, "1");
      else window.localStorage.removeItem(PANEL_HIDDEN_KEY);
    } catch {
      // Private mode or storage full: the choice lasts until reload.
    }
  }, []);
  const isDark = theme.palette.mode === "dark";
  // On the public /shared/<token> page the issue arrives with the share and
  // the page is read-only: no fetches, no triage, no analysis runs.
  const shared = useSharedIssue();
  const canTriage = useCanTriageErrorFeed();
  const { id: routeId } = useParams();
  const id = shared ? shared.issue?.row?.cluster_id : routeId;
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { activeTab, setActiveTab } = useErrorFeedStore();
  const baseApiParams = useErrorFeedApiParams();
  const [navOffset, setNavOffset] = useState(() =>
    computeNavWindowOffset(baseApiParams.offset),
  );
  const navListParams = useMemo(
    () => ({ ...baseApiParams, limit: NAV_WINDOW_SIZE, offset: navOffset }),
    [baseApiParams, navOffset],
  );
  const issueListQuery = useErrorFeedList(navListParams, {
    enabled: !shared,
  });
  const issueIds = useMemo(
    () => (issueListQuery?.data?.data ?? []).map((r) => r.cluster_id),
    [issueListQuery?.data],
  );
  const currentIssueIdx = issueIds.indexOf(id);
  const totalIssues = useMemo(() => {
    const serverTotal = issueListQuery?.data?.total;
    const minTotal = navOffset + issueIds.length;
    return typeof serverTotal === "number" && serverTotal >= 0
      ? Math.max(serverTotal, minTotal)
      : minTotal;
  }, [issueListQuery?.data?.total, navOffset, issueIds.length]);
  const absoluteIssueIdx =
    currentIssueIdx >= 0 ? navOffset + currentIssueIdx : -1;

  // Keep the 200-row navigation window centered when stepping onto a window
  // boundary so prev/next (J/K) continues working past the first 200 issues.
  useEffect(() => {
    if (shared || !issueListQuery?.data) return;
    if (currentIssueIdx === -1) {
      if (navOffset > 0) {
        setNavOffset(0);
      }
      return;
    }
    const atStartEdge = currentIssueIdx === 0 && navOffset > 0;
    const atEndEdge =
      currentIssueIdx === issueIds.length - 1 &&
      navOffset + issueIds.length < totalIssues;
    if (atStartEdge || atEndEdge) {
      const nextOffset = computeNavWindowOffset(navOffset + currentIssueIdx);
      if (nextOffset !== navOffset) {
        setNavOffset(nextOffset);
      }
    }
  }, [
    shared,
    issueListQuery?.data,
    currentIssueIdx,
    issueIds.length,
    navOffset,
    totalIssues,
  ]);

  const prevIssueId =
    currentIssueIdx > 0 ? issueIds[currentIssueIdx - 1] : null;
  const nextIssueId =
    currentIssueIdx >= 0 && currentIssueIdx < issueIds.length - 1
      ? issueIds[currentIssueIdx + 1]
      : null;

  const [linearPickerOpen, setLinearPickerOpen] = useState(false);
  const [shareDialogOpen, setShareDialogOpen] = useState(false);
  const [clusterIdCopied, setClusterIdCopied] = useState(false);
  const [exportAnchor, setExportAnchor] = useState(null);
  const [moreAnchor, setMoreAnchor] = useState(null);
  const [shortcutsAnchor, setShortcutsAnchor] = useState(null);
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
  const requestedProjectId = searchParams.get("project_id") || undefined;
  const { data: fetchedDetail, isLoading } = useErrorFeedDetail(id, {
    enabled: !shared && resolvedId === id,
    retry: false,
    projectId: requestedProjectId,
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

  const goToPrevIssue = useCallback(() => {
    if (prevIssueId) navigate(`/dashboard/error-feed/${prevIssueId}`);
  }, [navigate, prevIssueId]);

  const goToNextIssue = useCallback(() => {
    if (nextIssueId) navigate(`/dashboard/error-feed/${nextIssueId}`);
  }, [navigate, nextIssueId]);

  // Global triage keyboard shortcuts (J/K next/prev issue, 1-4 tabs, E resolve, Esc list, ? help)
  useEffect(() => {
    if (shared) return undefined;
    const onKeyDown = (e) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return;
      const tag = (e.target?.tagName || "").toUpperCase();
      if (
        tag === "INPUT" ||
        tag === "TEXTAREA" ||
        tag === "SELECT" ||
        e.target?.isContentEditable
      ) {
        return;
      }
      // Pause page shortcuts while any modal/drawer (including persistent TraceDetailDrawerV2) is open
      if (
        document.querySelector(
          '.MuiDrawer-modal .MuiDrawer-paper, [role="dialog"]',
        ) ||
        Array.from(
          document.querySelectorAll(".MuiDrawer-docked .MuiDrawer-paper"),
        ).some((el) => {
          const style = window.getComputedStyle(el);
          return (
            style.visibility !== "hidden" &&
            style.display !== "none" &&
            el.getBoundingClientRect().width > 300
          );
        })
      ) {
        return;
      }
      if (e.key === "j" || e.key === "]") {
        if (nextIssueId) {
          e.preventDefault();
          navigate(`/dashboard/error-feed/${nextIssueId}`);
        }
      } else if (e.key === "k" || e.key === "[") {
        if (prevIssueId) {
          e.preventDefault();
          navigate(`/dashboard/error-feed/${prevIssueId}`);
        }
      } else if (e.key === "1") {
        setActiveTab("overview");
      } else if (e.key === "2") {
        setActiveTab("traces");
      } else if (e.key === "3") {
        setActiveTab("trends");
      } else if (e.key === "4") {
        setActiveTab("analyze");
      } else if (
        canTriage &&
        e.key === "e" &&
        currentError?.cluster_id &&
        !updateIssue.isPending
      ) {
        e.preventDefault();
        updateIssue.mutate({
          clusterId: currentError.cluster_id,
          status:
            currentError.status === "resolved" ? "for_review" : "resolved",
        });
      } else if (
        e.key === "Escape" &&
        !moreAnchor &&
        !shortcutsAnchor &&
        !exportAnchor
      ) {
        navigate("/dashboard/error-feed");
      } else if (e.key === "?") {
        e.preventDefault();
        setShortcutsAnchor((cur) =>
          cur ? null : document.getElementById("ef-shortcuts-btn"),
        );
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    shared,
    canTriage,
    nextIssueId,
    prevIssueId,
    navigate,
    setActiveTab,
    currentError,
    updateIssue,
    moreAnchor,
    shortcutsAnchor,
    exportAnchor,
  ]);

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
  const typeLabel = errorTypeLabel(currentError.error?.type);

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
      data-testid="issue-page"
      sx={{
        display: "flex",
        // On a phone the page scrolls as one, with the Triage panel at its end.
        flexDirection: { xs: "column", md: "row" },
        flex: 1,
        height: "100%",
        overflow: { xs: "auto", md: "hidden" },
        bgcolor: "background.paper",
      }}
    >
      {/* ── Main column ── */}
      <Box
        sx={{
          flex: { xs: "none", md: 1 },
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
          <Stack
            direction={{ xs: "column", md: "row" }}
            alignItems={{ xs: "stretch", md: "center" }}
            gap={{ xs: 1, md: 2 }}
          >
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
                      <Iconify icon="solar:arrow-left-linear" width={14} />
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
            </Stack>

            <Stack
              data-testid="issue-actions"
              direction="row"
              alignItems="center"
              gap={0.75}
              flexShrink={0}
              flexWrap={{ xs: "wrap", md: "nowrap" }}
            >
              {!shared && absoluteIssueIdx >= 0 && (
                <Stack
                  direction="row"
                  alignItems="center"
                  gap={0.25}
                  sx={{
                    bgcolor: "background.neutral",
                    borderRadius: "6px",
                    px: 0.4,
                    py: 0.15,
                  }}
                >
                  <Tooltip title="Previous issue (K)" arrow>
                    <span>
                      <IconButton
                        size="small"
                        aria-label="Previous issue"
                        disabled={!prevIssueId}
                        onClick={goToPrevIssue}
                        sx={{ p: 0.25 }}
                      >
                        <Iconify
                          icon="solar:alt-arrow-left-linear"
                          width={13}
                        />
                      </IconButton>
                    </span>
                  </Tooltip>
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{
                      px: 0.5,
                      fontVariantNumeric: "tabular-nums",
                      userSelect: "none",
                    }}
                  >
                    {absoluteIssueIdx + 1} / {totalIssues}
                  </Typography>
                  <Tooltip title="Next issue (J)" arrow>
                    <span>
                      <IconButton
                        size="small"
                        aria-label="Next issue"
                        disabled={!nextIssueId}
                        onClick={goToNextIssue}
                        sx={{ p: 0.25 }}
                      >
                        <Iconify
                          icon="solar:alt-arrow-right-linear"
                          width={13}
                        />
                      </IconButton>
                    </span>
                  </Tooltip>
                </Stack>
              )}
              {!shared && (
                <Tooltip title="Keyboard shortcuts (?)" arrow>
                  <IconButton
                    id="ef-shortcuts-btn"
                    size="small"
                    aria-label="Keyboard shortcuts"
                    onClick={(e) =>
                      setShortcutsAnchor((cur) =>
                        cur ? null : e.currentTarget,
                      )
                    }
                    sx={{ color: "text.secondary" }}
                  >
                    <Iconify icon="solar:keyboard-linear" width={14} />
                  </IconButton>
                </Tooltip>
              )}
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
                    width={14}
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
                      <Iconify icon="solar:share-linear" width={14} />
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
                          width={14}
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
                    <MenuSectionLabel>Export</MenuSectionLabel>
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
                  {canTriage && (
                    <>
                      <Button
                        size="small"
                        variant="contained"
                        disabled={updateIssue.isPending}
                        startIcon={
                          <Iconify
                            icon={
                              currentError.status === "resolved"
                                ? "solar:refresh-linear"
                                : "solar:check-circle-linear"
                            }
                            width={13}
                          />
                        }
                        onClick={() =>
                          updateIssue.mutate({
                            clusterId: currentError.cluster_id,
                            status:
                              currentError.status === "resolved"
                                ? "for_review"
                                : "resolved",
                          })
                        }
                      >
                        {currentError.status === "resolved"
                          ? "Reopen"
                          : "Resolve"}
                      </Button>
                      <Tooltip title="More actions" arrow>
                        <IconButton
                          size="small"
                          aria-label="More actions"
                          aria-haspopup="menu"
                          onClick={(e) => setMoreAnchor(e.currentTarget)}
                          sx={{ color: "text.secondary" }}
                        >
                          <Iconify icon="solar:menu-dots-bold" width={16} />
                        </IconButton>
                      </Tooltip>
                      <Menu
                        anchorEl={moreAnchor}
                        open={Boolean(moreAnchor)}
                        onClose={() => setMoreAnchor(null)}
                        anchorOrigin={{
                          vertical: "bottom",
                          horizontal: "right",
                        }}
                        transformOrigin={{
                          vertical: "top",
                          horizontal: "right",
                        }}
                        slotProps={{
                          paper: { sx: { minWidth: 220, mt: 0.5 } },
                        }}
                      >
                        <MenuSectionLabel>Status</MenuSectionLabel>
                        {[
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
                          [
                            "escalating",
                            "Mark escalating",
                            "solar:graph-up-linear",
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
                        <MenuSectionLabel>Linear</MenuSectionLabel>
                        <ActionItem
                          icon="solar:add-square-linear"
                          label="Create Linear issue"
                          onClick={() => {
                            setMoreAnchor(null);
                            setLinearPickerOpen(true);
                          }}
                        />
                      </Menu>
                    </>
                  )}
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
          <Stack
            direction="row"
            alignItems="center"
            gap={1}
            minWidth={0}
            /* Full width under the title and buttons, on one line: long
               chips shorten with "…" and show in full on hover, so the
               header stays two rows at any width (TH-16385). */
            flexWrap="nowrap"
            sx={{ pl: shared ? 0 : 4, mt: 0.5, overflow: "hidden" }}
          >
            {typeLabel && (
              <Tooltip arrow title={typeLabel}>
                <Chip
                  size="small"
                  label={typeLabel}
                  data-testid="issue-header-type"
                  sx={{ flexShrink: 2, minWidth: 0 }}
                />
              </Tooltip>
            )}
            {currentError.project && (
              <Tooltip arrow title={currentError.project}>
                <Box
                  component={
                    !shared && currentError.project_id ? "button" : "div"
                  }
                  type={
                    !shared && currentError.project_id ? "button" : undefined
                  }
                  onClick={
                    !shared && currentError.project_id
                      ? () =>
                          navigate(
                            `/dashboard/observe/${currentError.project_id}`,
                          )
                      : undefined
                  }
                  data-testid="issue-header-project"
                  sx={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 0.6,
                    px: 1.1,
                    py: 0.4,
                    borderRadius: "6px",
                    border: "none",
                    minWidth: 0,
                    flexShrink: 1,
                    bgcolor: alpha(
                      theme.palette.primary.main,
                      isDark ? 0.14 : 0.08,
                    ),
                    color: "primary.main",
                    fontFamily: "inherit",
                    cursor:
                      !shared && currentError.project_id
                        ? "pointer"
                        : "default",
                    transition: "background-color 120ms",
                    ...(!shared && currentError.project_id
                      ? {
                          "&:hover": {
                            bgcolor: alpha(
                              theme.palette.primary.main,
                              isDark ? 0.22 : 0.14,
                            ),
                          },
                        }
                      : {}),
                  }}
                >
                  <Iconify
                    icon="solar:folder-with-files-linear"
                    width={12}
                    sx={{ color: "primary.main", flexShrink: 0 }}
                  />
                  <Typography
                    typography="s2"
                    fontWeight={600}
                    color="inherit"
                    noWrap
                  >
                    {currentError.project}
                  </Typography>
                  {!shared && currentError.project_id && (
                    <Iconify
                      icon="solar:arrow-right-up-linear"
                      width={11}
                      sx={{ flexShrink: 0 }}
                    />
                  )}
                </Box>
              </Tooltip>
            )}

            <Stack
              direction="row"
              alignItems="center"
              gap={0.6}
              sx={{
                px: 1.1,
                py: 0.4,
                borderRadius: "6px",
                bgcolor: "background.neutral",
                flexShrink: 0,
                whiteSpace: "nowrap",
              }}
            >
              <Iconify
                icon="solar:users-group-rounded-linear"
                width={12}
                sx={{ color: "text.secondary", flexShrink: 0 }}
              />
              <Typography
                typography="s2"
                color="text.secondary"
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                <Box
                  component="strong"
                  sx={{ color: "text.primary", fontWeight: 600 }}
                >
                  {currentError.users_affected?.toLocaleString() ?? 1}
                </Box>{" "}
                {currentError.users_affected === 1 ? "user" : "users"} affected
              </Typography>
            </Stack>

            <Box
              component="button"
              type="button"
              onClick={() => setActiveTab("traces")}
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.6,
                px: 1.1,
                py: 0.4,
                borderRadius: "6px",
                border: "none",
                bgcolor: "background.neutral",
                color: "text.secondary",
                fontFamily: "inherit",
                cursor: "pointer",
                flexShrink: 0,
                whiteSpace: "nowrap",
                transition: "background-color 120ms, color 120ms",
                "&:hover": {
                  bgcolor: "action.selected",
                  color: "text.primary",
                },
              }}
            >
              <Iconify
                icon="solar:layers-linear"
                width={12}
                sx={{ color: "text.secondary", flexShrink: 0 }}
              />
              <Typography
                typography="s2"
                color="inherit"
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                <Box
                  component="strong"
                  sx={{ color: "text.primary", fontWeight: 600 }}
                >
                  {currentError.trace_count?.toLocaleString() ?? 0}
                </Box>{" "}
                linked {currentError.trace_count === 1 ? "trace" : "traces"}
              </Typography>
              <Iconify icon="solar:arrow-right-linear" width={11} />
            </Box>
            {/* On the chip's line, not one of its own — the header stays two rows. */}
            <EscalationReason issue={currentError} inline />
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
                  <OverviewTab _error={currentError} />
                )}
                {activeTabKey === "traces" && (
                  <TracesTab
                    key={currentError.cluster_id}
                    error={currentError}
                  />
                )}
                {activeTabKey === "trends" && (
                  <TrendsTab error={currentError} />
                )}
              </Box>
            </Box>
          )}
        </Box>
      </Box>

      {/* ── Right sidebar: can be hidden to a thin strip; the choice is kept.
          The width animates, except for reduced motion. ── */}
      <Box
        data-testid="error-panel-slot"
        sx={{
          width: panelHidden ? 40 : 268,
          flexShrink: 0,
          display: "flex",
          overflow: "hidden",
          transition: theme.transitions.create("width", {
            duration: theme.transitions.duration.shorter,
            easing: theme.transitions.easing.easeInOut,
          }),
          "@media (prefers-reduced-motion: reduce)": { transition: "none" },
        }}
      >
        {panelHidden ? (
          <Stack
            component="aside"
            aria-label="Issue details"
            alignItems="center"
            data-testid="error-panel-strip"
            sx={{
              width: 40,
              flexShrink: 0,
              pt: 1.5,
              borderLeft: "1px solid",
              borderColor: "divider",
            }}
          >
            <Tooltip title="Show panel" placement="left" arrow>
              <IconButton
                ref={showPanelButtonRef}
                size="small"
                aria-label="Show panel"
                onClick={() => setPanelHidden(false)}
                sx={{ color: "text.secondary" }}
              >
                <Iconify icon="solar:double-alt-arrow-left-linear" width={16} />
              </IconButton>
            </Tooltip>
          </Stack>
        ) : (
          <ErrorMetadataPanel
            key={currentError.cluster_id}
            error={currentError}
            onHide={() => setPanelHidden(true)}
            hideButtonRef={hidePanelButtonRef}
          />
        )}
      </Box>

      {!shared && (
        <>
          <Popover
            open={Boolean(shortcutsAnchor)}
            anchorEl={shortcutsAnchor}
            onClose={() => setShortcutsAnchor(null)}
            anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
            transformOrigin={{ vertical: "top", horizontal: "right" }}
            PaperProps={{
              sx: {
                mt: 0.75,
                p: 1.5,
                width: 248,
                borderRadius: "8px",
                border: "1px solid",
                borderColor: "divider",
              },
            }}
          >
            <Typography
              typography="s2"
              fontWeight={600}
              color="text.primary"
              mb={1}
            >
              Keyboard shortcuts
            </Typography>
            <Stack gap={0.65}>
              {[
                ["J / ]", "Next issue"],
                ["K / [", "Previous issue"],
                ["1 – 4", "Switch tabs"],
                canTriage && ["E", "Resolve / reopen"],
                ["Esc", "Back to Error Feed"],
                ["?", "Toggle this help"],
              ]
                .filter(Boolean)
                .map(([keyLabel, desc]) => (
                  <Stack
                    key={keyLabel}
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    gap={1}
                  >
                    <Typography typography="s3" color="text.secondary">
                      {desc}
                    </Typography>
                    <Box
                      component="kbd"
                      sx={{
                        px: 0.75,
                        py: 0.15,
                        borderRadius: "4px",
                        bgcolor: "background.neutral",
                        border: "1px solid",
                        borderColor: "divider",
                        fontSize: "10px",
                        fontFamily: "monospace",
                        color: "text.primary",
                      }}
                    >
                      {keyLabel}
                    </Box>
                  </Stack>
                ))}
            </Stack>
          </Popover>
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
