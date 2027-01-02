import React, {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import PropTypes from "prop-types";
import { useIsObserveViewer } from "../utils/observeAccess";
import { useParams } from "react-router";
import { Link as RouterLink } from "react-router-dom";
import {
  Badge,
  Box,
  Button,
  DialogContent,
  DialogTitle,
  IconButton,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Popover,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { ThemeProvider, useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import DisplayPanel from "./DisplayPanel";
import TraceFilterPanel from "./TraceFilterPanel";
import InputOutputSearch from "./InputOutputSearch.jsx";
import { isInputOutputSearchFilter } from "./inputOutputSearch";
import { isScoreFilter } from "./scoreFilter";
import BulkActionsBar from "./BulkActionsBar";
import BulkExportButton from "./BulkExportButton";
import CustomTooltip from "src/components/tooltip";
import EvaluateMenu from "./InstantEval/EvaluateMenu";
import { unitMeta } from "./InstantEval/instantEvalUnits";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import {
  CAPABILITY,
  useFeatureAllowed,
  useFeatureDenied,
} from "src/hooks/useCapabilities";
import { pillIconSx, pillSx } from "./toolbarStyles";
import { useTabStoreShallow } from "./tabStore";
import CustomDateRangePicker from "src/components/custom-datepicker/DatePicker";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";
import { observePresetDateFilter } from "../timeWindowPresets";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import { useTopicsTabEnabled } from "src/sections/topics/topicsTabFlag";
import {
  apiFiltersToPanelRows,
  filterPanelSettings,
  panelRowsToApiFilters,
  TIMESTAMP_FILTER_FIELD,
} from "../observeFilterConfig";

// Filters the panel has no row for: the search box edits one, and a score
// filter (from the Annotation scores page) is read and removed as a chip.
const hasNoPanelRow = (filter) =>
  isInputOutputSearchFilter(filter) || isScoreFilter(filter);

const DATE_OPTIONS = [
  { key: "Today", label: "Today" },
  { key: "Yesterday", label: "Yesterday" },
  { key: "7D", label: "Past 7D" },
  { key: "30D", label: "Past 30D" },
  { key: "3M", label: "Past 3M" },
  { key: "6M", label: "Past 6M" },
  { key: "12M", label: "Past 12M" },
  { key: "Custom", label: "Custom range" },
];

// Scope the label treatment to this one phone field; the shared search
// keeps the same draft, validation and filter behavior.
const searchLabel = "Search input or output";
const phoneSearchTheme = (theme) => {
  const textField = theme.components?.MuiTextField;
  return {
    ...theme,
    components: {
      ...theme.components,
      MuiTextField: {
        ...textField,
        defaultProps: {
          ...textField?.defaultProps,
          placeholder: searchLabel,
          inputProps: { "aria-label": searchLabel },
          InputLabelProps: {
            shrink: true,
            sx: { "&&&&": { display: "none" } },
          },
        },
      },
    },
  };
};

const PHONE_PILL = { height: 32 };

function PhoneEvaluationAction({ title, detail, feature, onClick, to }) {
  const denied = useFeatureDenied(feature);
  return (
    <ListItemButton
      {...(to ? { component: RouterLink, to } : {})}
      onClick={onClick}
    >
      <ListItemText
        primary={
          <>
            {title}
            {denied && <EnterpriseMark sx={{ ml: 0.75 }} />}
          </>
        }
        secondary={detail}
      />
    </ListItemButton>
  );
}

PhoneEvaluationAction.propTypes = {
  title: PropTypes.string.isRequired,
  detail: PropTypes.string.isRequired,
  feature: PropTypes.string.isRequired,
  onClick: PropTypes.func.isRequired,
  to: PropTypes.string,
};

// Only the server's explicit "no" takes the export away. While its answer is
// loading or could not be read, a refused export request shows the reason.
function ObserveExport(props) {
  const { allowed, isKnown, reason } = useFeatureAllowed(
    CAPABILITY.OBSERVE_EXPORTS,
  );
  const unavailableReason =
    isKnown && !allowed
      ? reason || "This installation cannot store private export files."
      : undefined;
  return <BulkExportButton {...props} unavailableReason={unavailableReason} />;
}

// Views whose rows Instant eval can ask about (traces mode covers the Spans
// tab too). Insights runs on all of them but spans.
const ASK_MODES = new Set(["traces", "sessions", "users"]);

// The trace list's Trace / Spans toggle: spans one click away, on the same
// Group-by setting as Display → "Group traces by" (keys from its options,
// labels from the old Trace and Spans tabs).
const SPAN_TOGGLE_OPTIONS = [
  { key: "trace", label: "Trace" },
  { key: "span", label: "Spans" },
];

// One pill of two halves, with the toolbar pill's border, type and height.
const spanToggleGroupSx = {
  height: 26,
  p: 0,
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "4px",
  overflow: "hidden",
  bgcolor: "background.paper",
};
const spanToggleSx = {
  textTransform: "none",
  fontWeight: 500,
  fontSize: 11,
  fontFamily: "'IBM Plex Sans', sans-serif",
  height: 24,
  px: 1,
  py: 0,
  color: "text.primary",
  bgcolor: "background.paper",
  border: 0,
  borderRadius: 0,
  "&:hover": { bgcolor: "background.neutral" },
  "&.Mui-selected, &.Mui-selected:hover": {
    bgcolor: "action.selected",
    color: "text.primary",
  },
};

const ObserveToolbar = ({
  // Mode: "traces" (default) | "sessions" | "users"
  mode = "traces",
  // Explicit project scope for mounts whose route has no `observeId` (for
  // example a cross-project Users detail page after its Project filter is
  // selected). TraceFilterPanel otherwise cannot load either its property
  // catalog or retained attribute-key catalog on those mounts.
  projectId,
  // Cross-project user detail has no route project. Its unified catalog is
  // authorized by the active workspace until a Project filter narrows it.
  allowWorkspaceScope = false,
  // When true, always render inline (skip the #observe-toolbar-slot portal).
  // Used by pages that mount their own toolbar outside the main ObserveTabBar,
  // e.g., the User Detail Page.
  inline = false,
  // Date
  dateLabel,
  dateFilter,
  setDateFilter,
  // Committed content search lives in the parent's canonical filter state.
  inputOutputSearch = "",
  inputOutputSearchScope = "",
  inputOutputSearchTarget = "primary",
  onInputOutputSearchChange,
  // Filter
  // `{from, to}` of the list the filter panel edits; its Skills pickers read
  // values for that range.
  skillPickerWindow: skillValueRange,
  hasActiveFilter,
  // How many filters are applied, when the caller knows; the phone Filter
  // icon shows it.
  activeFilterCount,
  canSaveView: canSaveViewProp,
  onSaveView,
  saveViewLabel = "Save view",
  isSavingView = false,
  isFilterOpen,
  onFilterToggle,
  onApplyExtraFilters,
  // Called when the panel's Clear all (or empty Apply) resets extraFilters
  // — owns the localStorage cleanup parent state can't reach from here.
  onClearExtraFilters,
  onClearCompareExtraFilters,
  // Filter fields override (for sessions/users)
  filterFields,
  // LLM Tracing tab ("trace" | "spans") — when set, TraceFilterPanel
  // prepends the matching id filter(s) to its property picker.
  tab,
  // Columns
  columns,
  onColumnVisibilityChange,
  setColumns: _setColumns,
  onAutoSize,
  autoSizeAllCols,
  onAddCustomColumn,
  // Row height
  cellHeight,
  setCellHeight,
  // View mode (graph/agentGraph/agentPath)
  viewMode,
  onViewModeChange,
  agentGraphEnabled = true,
  // Evals
  hasEvalFilter,
  onToggleEvalFilter,
  showEvalToggle,
  // Metrics
  showErrors,
  onToggleErrors,
  showNonAnnotated,
  onToggleNonAnnotated,
  // Filter traces and their spans by the parent trace's bookmark.
  bookmarkedOnly = false,
  onToggleBookmarked,
  // Group
  groupBy,
  hiddenGroupByOptions,
  onGroupByChange,
  // Grid: the rows in view, when known (Evaluate's Ask tip names them).
  rowCount,
  // Compare
  onCompareToggle,
  isCompareActive,
  // Set on a view that draws no graphs (e.g. Sessions on a user's page):
  // Compare graph stays listed but disabled, with this reason.
  compareDisabledReason,
  // Bulk actions
  selectedCount,
  onClearSelection,
  onBulkAction,
  bulkActions,
  isSimulator,
  allMatching,
  selectedCountIsLowerBound,
  // Add Evals button
  excludeSimulationCalls,
  onToggleSimulationCalls,
  graphFilters,
  // View persistence
  onResetView,
  onSetDefaultView,
  // Set on a view that cannot share its view (e.g. Traces or Sessions on a
  // user's page): "Share with project" stays listed but disabled, with this
  // reason.
  setDefaultDisabledReason,
  // The action's label, for a caller whose action saves without sharing;
  // DisplayPanel says "Share with project" otherwise.
  setDefaultLabel,
  onSaveAsNewView,
  // External filter anchor (compare mode)
  externalFilterAnchor,
  // Compare mode: which graph's filter is being edited
  filterTarget,
  onApplyCompareExtraFilters,
  // Evaluate menu: Add evaluators opens a prefilled task-create draft;
  // Ask a question opens the Ask page on this view's date and filters; Find
  // patterns hands the view to a new Insights report.
  onAddEvals,
  onInstantEval,
  onInsights,
  onScoreAnalytics,
  // Bulk export configuration (projectId, rowType, filters, attributeKeys, bookmarkedOnly)
  bulkExport,
  // Spans view — swaps "Trace Name" filter label to "Span Name"
  isSpansView = false,
  // A view's own actions at the end of the row, after Evaluate (Users'
  // Open Topics), so they sit in the toolbar rather than a row of their own.
  endActions = null,
}) => {
  // A Viewer reads every list; the server refuses them the writes offered
  // here: saving or sharing a view, and an evaluation task.
  const viewsOnly = useIsObserveViewer();
  const canStartRuns = useCanStartRuns();
  const isViewer = viewsOnly || !canStartRuns;
  const canSaveView = Boolean(canSaveViewProp) && !isViewer;
  const addEvalsDisabledReason = isViewer
    ? viewerCant("add evaluators")
    : mode === "traces" && bookmarkedOnly && !isSimulator
      ? "Turn off Bookmarked to add evaluators. Saved tasks cannot filter by bookmark."
      : undefined;
  const bookmarkHint = isSpansView
    ? "Show spans from the 5,000 most recently bookmarked traces"
    : "Show bookmarked traces only";
  // Traces, Sessions and project Users draw a Compare graph with its own
  // date and filters. The standalone users page (no observeId, as in
  // DisplayPanel) and a view with a compareDisabledReason draw none, so they
  // ignore compare flags restored from URLs, local storage or saved views.
  const { observeId } = useParams();
  const isStandaloneUsersPage = mode === "users" && !observeId;
  const isGraphCompareActive =
    !isStandaloneUsersPage &&
    !compareDisabledReason &&
    Boolean(isCompareActive);
  // Asking needs a project (the views only pass handlers when they have one)
  // and isn't offered in compare mode, nor on a simulator (voice) project:
  // Ask and Find patterns read the trace list, not the calls on screen (and
  // not its "Show simulated calls" toggle). The tab bar hides Insights there
  // the same way.
  const canAsk = ASK_MODES.has(mode) && !isGraphCompareActive && !isSimulator;
  const askUnit = mode === "traces" && isSpansView ? "spans" : mode;
  // With the Insights hub and Topics on, Evaluate also leads to the
  // project's Topics, which sorts every unit on its own (voice calls too).
  const topicsOn = useTopicsTabEnabled();
  const topicsHref =
    topicsOn && observeId && ASK_MODES.has(mode)
      ? hubPath(observeId, HUB_TABS.TOPICS)
      : undefined;
  // Trace / Spans shows where Display's "Group traces by" switches this list
  // between traces and spans: a traces toolbar with a grouping handler that
  // offers both. Sessions and Users group by navigating to another view.
  const showSpanToggle =
    mode === "traces" &&
    typeof onGroupByChange === "function" &&
    SPAN_TOGGLE_OPTIONS.every(
      (option) => !hiddenGroupByOptions?.includes(option.key),
    );
  const [searchReset, setSearchReset] = useState(0);
  const [displayAnchor, setDisplayAnchor] = useState(null);
  const [exportAnchor, setExportAnchor] = useState(null);
  const showBulkExport = Boolean(bulkExport?.projectId);
  // On a phone Bookmarked and Display sit in one "More" menu, so the
  // toolbar keeps Trace/Spans, search, date, Filter and Evaluate in two
  // lines. From sm up they stay buttons.
  const theme = useTheme();
  const isPhone = useMediaQuery(theme.breakpoints.down("sm"), { noSsr: true });
  const oneRowTraceToolbar =
    isPhone && mode === "traces" && !(selectedCount > 0);
  const [sheetOpen, setSheetOpen] = useState(false);
  const sheetTitleId = useId();
  const [moreAnchor, setMoreAnchor] = useState(null);
  const moreButtonRef = useRef(null);
  const moreMenuId = useId();
  const showBookmarked =
    mode === "traces" && typeof onToggleBookmarked === "function";
  const filterButtonRef = useRef(null);
  const [filterButtonEl, setFilterButtonEl] = useState(null);
  // Callers without graphFilters keep the last applied rows locally.
  const [appliedPanelFilters, setAppliedPanelFilters] = useState(null);
  const [dateAnchor, setDateAnchor] = useState(null);
  const [customDateOpen, setCustomDateOpen] = useState(false);
  const dateButtonRef = useRef(null);
  // A viewport or selection change can remove the old More and Date anchors.
  useEffect(() => {
    setMoreAnchor(null);
    setDisplayAnchor(null);
    setExportAnchor(null);
    setSheetOpen(false);
    setDateAnchor(null);
    setCustomDateOpen(false);
  }, [isPhone, oneRowTraceToolbar]);
  // The panel's catalog settings for this mode (see filterPanelSettings).
  const {
    effectiveFilterTab,
    propertyNamespace,
    source: filterValueSource,
    attributeSource,
  } = filterPanelSettings({ mode, tab, isSimulator });
  // The Traces list and the Spans view also filter their rows by Timestamp.
  const panelFilterFields = useMemo(
    () =>
      mode === "traces" &&
      (effectiveFilterTab === "trace" || effectiveFilterTab === "spans")
        ? [...(filterFields || []), TIMESTAMP_FILTER_FIELD]
        : filterFields,
    [mode, effectiveFilterTab, filterFields],
  );
  const setFilterButtonNode = useCallback((node) => {
    filterButtonRef.current = node;
    setFilterButtonEl(node);
  }, []);

  const handleDateOptionChange = (option) => {
    setDateAnchor(null);
    if (!setDateFilter) return;
    if (option === "Custom") {
      setCustomDateOpen(true);
      return;
    }
    // One shared window per preset: hour-floored start, next-midnight end,
    // identical to the default load (see observePresetDateFilter).
    const filter = observePresetDateFilter(option);
    if (filter)
      setDateFilter((prev) => ({
        ...prev,
        dateFilter: filter,
        dateOption: option,
      }));
  };

  // Derived during render, not synced in an effect: TraceFilterPanel seeds its
  // rows on the render it opens, which is also the render a graph Filter
  // button switches filterTarget, so an effect would hand it the other
  // graph's filters.
  const graphPanelFilters = useMemo(
    () =>
      apiFiltersToPanelRows(
        graphFilters?.filter((filter) => !hasNoPanelRow(filter)),
      ),
    [graphFilters],
  );
  const panelFilters =
    graphFilters === undefined ? appliedPanelFilters : graphPanelFilters;
  // The number the phone Filter icon shows: the caller's count, else the
  // rows of the filters this toolbar applied.
  const filterCount = Number.isSafeInteger(activeFilterCount)
    ? activeFilterCount
    : hasActiveFilter && Array.isArray(panelFilters)
      ? panelFilters.length
      : 0;
  const { openCreateModal } = useTabStoreShallow((s) => ({
    openCreateModal: s.openCreateModal,
  }));

  // Find the portal target in the tab bar
  const [portalTarget, setPortalTarget] = useState(null);
  // Before the first paint: the bar would stand in the page and then jump.
  useLayoutEffect(() => {
    // Wait for the tab bar to render the slot
    const el = document.getElementById("observe-toolbar-slot");
    if (el) setPortalTarget(el);
    // Retry in case the slot renders after this component
    const timer = setTimeout(() => {
      const el2 = document.getElementById("observe-toolbar-slot");
      if (el2) setPortalTarget(el2);
    }, 100);
    return () => clearTimeout(timer);
  }, []);

  const clearPanelFilters = () => {
    setAppliedPanelFilters(null);
    // The panel can edit a different graph from the search input. Only
    // clearing the search's own graph should cancel its uncommitted draft.
    const clearedTarget = filterTarget === "compare" ? "compare" : "primary";
    if (clearedTarget === inputOutputSearchTarget) {
      setSearchReset((version) => version + 1);
    }
    if (filterTarget === "compare") {
      if (onClearCompareExtraFilters) onClearCompareExtraFilters();
      else onApplyCompareExtraFilters?.([]);
    } else {
      if (onClearExtraFilters) onClearExtraFilters();
      else onApplyExtraFilters?.([]);
    }
  };

  const showSearch =
    mode === "traces" && !isSimulator && onInputOutputSearchChange;
  const search = showSearch && (
    <InputOutputSearch
      key={`${inputOutputSearchScope}:${tab}:${searchReset}`}
      value={inputOutputSearch}
      onChange={onInputOutputSearchChange}
    />
  );
  const showReloadSlot = isPhone && !inline && Boolean(observeId);
  const notifyReloadSlot = useCallback(() => {
    // Ref cleanup runs before React removes the old host node.
    queueMicrotask(() =>
      window.dispatchEvent(new Event("observe-phone-reload-slot-change")),
    );
  }, []);
  const compactDate =
    DATE_OPTIONS.find((option) => option.label === dateLabel)?.key || "Custom";
  const saveView = () => {
    if (typeof onSaveView === "function") {
      onSaveView();
      return;
    }
    // Use the create-view trigger on mount paths without a save handler.
    const createBtn = document.querySelector("[data-create-view-btn]");
    if (createBtn) createBtn.click();
    else openCreateModal();
  };

  const spanToggle = showSpanToggle && (
    <ToggleButtonGroup
      exclusive
      size="small"
      value={groupBy === "span" ? "span" : "trace"}
      onChange={(_, key) => {
        if (key && key !== groupBy) onGroupByChange(key);
      }}
      aria-label="Group traces by"
      sx={spanToggleGroupSx}
    >
      {SPAN_TOGGLE_OPTIONS.map((option) => (
        <ToggleButton key={option.key} value={option.key} sx={spanToggleSx}>
          {option.label}
        </ToggleButton>
      ))}
    </ToggleButtonGroup>
  );
  const searchControls = (
    <>
      {!oneRowTraceToolbar && spanToggle}
      {isPhone && search ? (
        <ThemeProvider theme={phoneSearchTheme}>{search}</ThemeProvider>
      ) : (
        search
      )}
      {showReloadSlot && (
        <Box
          ref={notifyReloadSlot}
          id="observe-phone-reload-slot"
          data-observe-id={observeId}
          sx={{
            display: "flex",
            flexShrink: 0,
            "&:empty": { display: "none" },
          }}
        />
      )}
    </>
  );

  const datePicker = (
    <CustomDateRangePicker
      open={customDateOpen}
      onClose={() => setCustomDateOpen(false)}
      anchorEl={dateButtonRef.current}
      value={dateFilter?.dateFilter}
      setDateFilter={(range) => {
        setDateFilter?.((prev) => ({
          ...prev,
          dateFilter: range,
          dateOption: "Custom",
        }));
        setCustomDateOpen(false);
      }}
      setDateOption={() => {}}
    />
  );
  const dateControl = dateLabel && !isGraphCompareActive && (
    <>
      <Button
        ref={dateButtonRef}
        variant="outlined"
        size="small"
        startIcon={<Iconify icon="solar:calendar-linear" width={14} />}
        endIcon={
          isPhone ? undefined : (
            <Iconify icon="solar:alt-arrow-down-linear" width={13} />
          )
        }
        aria-label={isPhone ? dateLabel : undefined}
        onClick={(e) => setDateAnchor(e.currentTarget)}
        sx={{ ...pillSx }}
      >
        {isPhone ? compactDate : dateLabel}
      </Button>
      <Popover
        open={Boolean(dateAnchor)}
        anchorEl={dateAnchor}
        onClose={() => setDateAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: { sx: { mt: 0.5, borderRadius: "8px", minWidth: 140 } },
        }}
      >
        {DATE_OPTIONS.map((opt) => (
          <MenuItem
            key={opt.key}
            selected={dateFilter?.dateOption === opt.key}
            onClick={() => handleDateOptionChange(opt.key)}
            sx={{ py: 0.75 }}
          >
            {opt.label}
          </MenuItem>
        ))}
      </Popover>
      {datePicker}
    </>
  );
  const closeSheet = () => {
    setSheetOpen(false);
    setDateAnchor(null);
    setCustomDateOpen(false);
  };
  const actFromSheet = (action) => () => {
    closeSheet();
    action();
  };
  // Guard the action itself so a direct call cannot save an unscoped draft.
  const handleAddEvals = () => {
    if (addEvalsDisabledReason) return;
    if (sheetOpen) closeSheet();
    onAddEvals?.();
  };
  const meta = unitMeta(askUnit);
  const hasEvaluateActions = Boolean(
    (canAsk && (onInstantEval || (!isSpansView && onInsights))) ||
      onAddEvals ||
      onScoreAnalytics ||
      topicsHref,
  );
  const phoneSheet = (
    <ClosableDialog
      open={sheetOpen}
      onClose={closeSheet}
      aria-labelledby={sheetTitleId}
      fullWidth
      maxWidth="xs"
      slotProps={{
        paper: {
          sx: {
            m: 0,
            mt: "auto",
            width: "100%",
            pb: "env(safe-area-inset-bottom, 0px)",
          },
        },
      }}
    >
      <DialogTitle id={sheetTitleId} sx={{ pr: 7 }}>
        Trace list options
      </DialogTitle>
      <DialogContent dividers sx={{ px: 2 }}>
        {dateLabel && !isGraphCompareActive && (
          <Stack gap={0.75} mb={1.5}>
            <Typography variant="caption" color="text.secondary">
              {`Date range: ${dateLabel}`}
            </Typography>
            <Stack
              direction="row"
              gap={0.5}
              flexWrap="wrap"
              role="group"
              aria-label="Date range"
            >
              {DATE_OPTIONS.map(({ key, label }) => {
                const selected = dateFilter?.dateOption === key;
                return (
                  <Button
                    key={key}
                    ref={key === "Custom" ? dateButtonRef : undefined}
                    variant="outlined"
                    size="small"
                    aria-pressed={selected}
                    onClick={() => handleDateOptionChange(key)}
                    sx={{
                      ...pillSx,
                      minWidth: 0,
                      bgcolor: selected
                        ? "action.selected"
                        : "background.paper",
                    }}
                  >
                    {label}
                  </Button>
                );
              })}
            </Stack>
            {datePicker}
          </Stack>
        )}
        {spanToggle && (
          <Stack gap={0.75} mb={1.5}>
            <Typography variant="caption" color="text.secondary">
              Rows grouped by
            </Typography>
            {spanToggle}
          </Stack>
        )}
        <Box role="group" aria-label="View actions">
          {canSaveView && (
            <ListItemButton onClick={actFromSheet(saveView)}>
              <ListItemText primary="Save view" />
            </ListItemButton>
          )}
          {showBookmarked && (
            <ListItemButton
              role="checkbox"
              aria-label="Bookmarked"
              aria-checked={Boolean(bookmarkedOnly)}
              selected={Boolean(bookmarkedOnly)}
              onClick={actFromSheet(onToggleBookmarked)}
            >
              <ListItemIcon>
                <Iconify
                  icon={
                    bookmarkedOnly ? "solar:star-bold" : "solar:star-linear"
                  }
                  width={14}
                />
              </ListItemIcon>
              <ListItemText primary="Bookmarked" secondary={bookmarkHint} />
            </ListItemButton>
          )}
          <ListItemButton
            aria-label="Display"
            onClick={actFromSheet(() =>
              setDisplayAnchor(moreButtonRef.current),
            )}
          >
            <ListItemIcon>
              <Iconify icon="solar:tuning-2-linear" width={14} />
            </ListItemIcon>
            <ListItemText
              primary="Display"
              secondary="Columns, row height, chart type and compare"
            />
          </ListItemButton>
          {showBulkExport && (
            <ListItemButton
              aria-label="Export"
              onClick={actFromSheet(() =>
                setExportAnchor(moreButtonRef.current),
              )}
            >
              <ListItemIcon>
                <Iconify icon="solar:download-minimalistic-linear" width={16} />
              </ListItemIcon>
              <ListItemText
                primary="Export"
                secondary="Export rows or manage export schedules"
              />
            </ListItemButton>
          )}
        </Box>
        {hasEvaluateActions && (
          <Box role="group" aria-label="Evaluate">
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ mt: 1, display: "block" }}
            >
              Evaluate
            </Typography>
            {canAsk && onInstantEval && (
              <PhoneEvaluationAction
                title="Ask a question"
                detail={`Ask AI about these ${meta.plural}: get an answer for a sample or every ${meta.noun} in view.`}
                feature={CAPABILITY.INSTANT_EVAL}
                onClick={actFromSheet(onInstantEval)}
              />
            )}
            {canAsk && !isSpansView && onInsights && (
              <PhoneEvaluationAction
                title="Find patterns"
                detail={`Start an Insights report on these ${meta.plural}.`}
                feature={CAPABILITY.INSIGHTS}
                onClick={actFromSheet(onInsights)}
              />
            )}
            {onAddEvals && (
              <ListItemButton
                disabled={Boolean(addEvalsDisabledReason)}
                onClick={handleAddEvals}
              >
                <ListItemText
                  primary="Add evaluators"
                  secondary={
                    addEvalsDisabledReason ||
                    "Run saved evaluators on this view, once or continuously."
                  }
                />
              </ListItemButton>
            )}
            {onScoreAnalytics && (
              <ListItemButton onClick={actFromSheet(onScoreAnalytics)}>
                <ListItemText
                  primary="Annotation scores"
                  secondary="What people, end users and the API scored here."
                />
              </ListItemButton>
            )}
            {/* As the desktop Evaluate menu: the project's Topics, which
                sorts every unit on its own. */}
            {topicsHref && (
              <PhoneEvaluationAction
                title="Sort into topics"
                detail={`Always on. Groups every ${meta.noun} by itself, in Insights › Topics.`}
                feature={CAPABILITY.INSIGHTS}
                to={topicsHref}
                onClick={closeSheet}
              />
            )}
          </Box>
        )}
      </DialogContent>
    </ClosableDialog>
  );

  // Beside the tabs the toolbar stands at the right of their line. Where it
  // has a line of its own under them, it fills that line: the search and
  // Trace / Spans at its start, the rest at its end. Narrower still, the
  // controls wrap instead of running past the screen edge; from md a wrapped
  // line stays right-aligned under the line above it.
  const toolbarContent = (
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      sx={{
        flexWrap: oneRowTraceToolbar ? "nowrap" : "wrap",
        justifyContent: { md: "flex-end" },
        minWidth: 0,
        maxWidth: "100%",
        ...((isPhone || !inline) && { width: "100%" }),
      }}
    >
      {isPhone ? (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            ...(oneRowTraceToolbar
              ? { flex: showSearch ? "1 1 0" : "0 0 auto" }
              : { width: showSearch || showSpanToggle ? "100%" : "auto" }),
            minWidth: 0,
            "& > .MuiToggleButtonGroup-root": { flexShrink: 0 },
            "& > .MuiTextField-root.MuiTextField-root": {
              minWidth: 0,
              flexBasis: 0,
            },
            "&:empty": { display: "none" },
          }}
        >
          {searchControls}
        </Box>
      ) : (
        // The search first: it keeps this Trace apart from the Trace tab.
        <>
          {search}
          {spanToggle}
          {(search || spanToggle) && <Box sx={{ flex: "1 1 0", ml: -1 }} />}
        </>
      )}

      {!oneRowTraceToolbar && dateControl}

      {/* Action buttons OR Bulk actions */}
      {selectedCount > 0 ? (
        <BulkActionsBar
          selectedCount={selectedCount}
          onClearSelection={onClearSelection}
          onAction={onBulkAction}
          isSimulator={isSimulator}
          actions={bulkActions}
          allMatching={allMatching}
          selectedCountIsLowerBound={selectedCountIsLowerBound}
        />
      ) : (
        <>
          {/* Filter — hidden in compare mode (each graph has its own). On a
              phone it is an icon with the number of active filters, so the
              bar stays one row. */}
          {!isGraphCompareActive && oneRowTraceToolbar && (
            <IconButton
              ref={setFilterButtonNode}
              aria-label={
                filterCount > 0 ? `Filter, ${filterCount} active` : "Filter"
              }
              onClick={onFilterToggle}
              sx={{
                ...pillSx,
                ...PHONE_PILL,
                minWidth: PHONE_PILL.height,
                px: filterCount > 0 ? 0.75 : 0,
                gap: 0.5,
                flexShrink: 0,
                bgcolor: isFilterOpen ? "action.hover" : "background.paper",
              }}
            >
              {hasActiveFilter && !(filterCount > 0) ? (
                <Badge variant="dot" color="error" overlap="circular">
                  <Iconify icon="solar:filter-linear" width={14} />
                </Badge>
              ) : (
                <Iconify icon="solar:filter-linear" width={14} />
              )}
              {filterCount > 0 && (
                <Typography
                  component="span"
                  variant="s2"
                  fontWeight={600}
                  aria-hidden
                >
                  {filterCount}
                </Typography>
              )}
            </IconButton>
          )}
          {!isGraphCompareActive && !oneRowTraceToolbar && (
            <Button
              ref={setFilterButtonNode}
              variant="outlined"
              size="small"
              startIcon={
                hasActiveFilter ? (
                  <Badge variant="dot" color="error" overlap="circular">
                    <Iconify icon="solar:filter-linear" width={14} />
                  </Badge>
                ) : (
                  <Iconify icon="solar:filter-linear" width={14} />
                )
              }
              onClick={onFilterToggle}
              sx={{
                ...pillSx,
                bgcolor: isFilterOpen ? "action.hover" : "background.paper",
              }}
            >
              Filter
            </Button>
          )}

          {/* Bookmarked — show only bookmarked traces */}
          {showBookmarked && !isPhone && (
            <CustomTooltip
              show
              title={isSpansView ? bookmarkHint : "Bookmarked"}
              placement="bottom"
              arrow
              size="small"
              type="black"
            >
              <Button
                variant="outlined"
                size="small"
                aria-label="Bookmarked"
                aria-pressed={Boolean(bookmarkedOnly)}
                onClick={onToggleBookmarked}
                sx={{
                  ...pillIconSx,
                  bgcolor: bookmarkedOnly
                    ? "action.selected"
                    : "background.paper",
                }}
              >
                <Iconify
                  icon={
                    bookmarkedOnly ? "solar:star-bold" : "solar:star-linear"
                  }
                  width={14}
                  sx={bookmarkedOnly ? { color: "warning.main" } : undefined}
                />
              </Button>
            </CustomTooltip>
          )}

          {/* Save view — updates the currently-active saved view in place
              when its state has diverged from the saved baseline. The "+"
              button in the tab bar handles save-as-new. */}
          {canSaveView && !isPhone && saveViewLabel === "Save view" && (
            <Typography variant="caption" color="text.secondary">
              Unsaved changes
            </Typography>
          )}
          {canSaveView && !isPhone && (
            <Button
              disabled={isSavingView}
              variant="outlined"
              size="small"
              startIcon={<Iconify icon="solar:diskette-linear" width={14} />}
              onClick={saveView}
              sx={{
                ...pillSx,
                borderColor: "primary.main",
                color: "primary.main",
                "&:hover": {
                  bgcolor: "action.hover",
                  borderColor: "primary.main",
                  color: "primary.main",
                },
              }}
            >
              {isSavingView ? "Saving…" : saveViewLabel}
            </Button>
          )}

          {/* Display */}
          {!isPhone && (
            <Button
              variant="outlined"
              size="small"
              startIcon={<Iconify icon="solar:tuning-2-linear" width={14} />}
              onClick={(e) => setDisplayAnchor(e.currentTarget)}
              sx={{
                ...pillSx,
              }}
            >
              Display
            </Button>
          )}

          {/* Export — bulk export jobs and scheduled exports */}
          {!isPhone && showBulkExport && (
            <CustomTooltip
              show
              title="Export"
              placement="bottom"
              arrow
              size="small"
              type="black"
            >
              <Button
                variant="outlined"
                size="small"
                aria-label="Export"
                aria-haspopup="dialog"
                aria-expanded={exportAnchor ? "true" : undefined}
                onClick={(e) => setExportAnchor(e.currentTarget)}
                sx={{
                  ...pillIconSx,
                  bgcolor: exportAnchor ? "action.hover" : "background.paper",
                }}
              >
                <Iconify icon="solar:download-minimalistic-linear" width={14} />
              </Button>
            </CustomTooltip>
          )}

          {/* More — Bookmarked and Display on a phone. The dot says the
              Bookmarked filter is on while its item is out of sight. */}
          {isPhone && !oneRowTraceToolbar && (
            <>
              <Button
                ref={moreButtonRef}
                variant="outlined"
                size="small"
                aria-label="More"
                aria-haspopup="menu"
                aria-expanded={moreAnchor ? "true" : undefined}
                aria-controls={moreAnchor ? moreMenuId : undefined}
                onClick={(e) => setMoreAnchor(e.currentTarget)}
                sx={{
                  ...pillSx,
                  minWidth: 26,
                  width: 26,
                  px: 0,
                  bgcolor:
                    moreAnchor || displayAnchor
                      ? "action.hover"
                      : "background.paper",
                }}
              >
                {(showBookmarked && bookmarkedOnly) || canSaveView ? (
                  <Badge
                    variant="dot"
                    color={
                      showBookmarked && bookmarkedOnly ? "error" : "primary"
                    }
                    overlap="circular"
                  >
                    <Iconify icon="solar:menu-dots-bold" width={14} />
                  </Badge>
                ) : (
                  <Iconify icon="solar:menu-dots-bold" width={14} />
                )}
              </Button>
              <Menu
                id={moreMenuId}
                anchorEl={moreAnchor}
                open={Boolean(moreAnchor)}
                onClose={() => setMoreAnchor(null)}
                anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                transformOrigin={{ vertical: "top", horizontal: "right" }}
                MenuListProps={{ dense: true }}
                slotProps={{
                  paper: {
                    sx: { mt: 0.5, borderRadius: "8px", minWidth: 160 },
                  },
                }}
              >
                {canSaveView && (
                  <MenuItem
                    onClick={() => {
                      setMoreAnchor(null);
                      saveView();
                    }}
                  >
                    <ListItemIcon>
                      <Iconify icon="solar:diskette-linear" width={14} />
                    </ListItemIcon>
                    <ListItemText primary="Save view" />
                  </MenuItem>
                )}
                {showBookmarked && (
                  <MenuItem
                    role="menuitemcheckbox"
                    aria-checked={Boolean(bookmarkedOnly)}
                    selected={Boolean(bookmarkedOnly)}
                    onClick={() => {
                      setMoreAnchor(null);
                      onToggleBookmarked();
                    }}
                  >
                    <ListItemIcon>
                      <Iconify
                        icon={
                          bookmarkedOnly
                            ? "solar:star-bold"
                            : "solar:star-linear"
                        }
                        width={14}
                        sx={
                          bookmarkedOnly ? { color: "warning.main" } : undefined
                        }
                      />
                    </ListItemIcon>
                    <ListItemText primary="Bookmarked" />
                  </MenuItem>
                )}
                <MenuItem
                  onClick={() => {
                    setMoreAnchor(null);
                    setDisplayAnchor(moreButtonRef.current);
                  }}
                >
                  <ListItemIcon>
                    <Iconify icon="solar:tuning-2-linear" width={14} />
                  </ListItemIcon>
                  <ListItemText primary="Display" />
                </MenuItem>
                {showBulkExport && (
                  <MenuItem
                    onClick={() => {
                      setMoreAnchor(null);
                      setExportAnchor(moreButtonRef.current);
                    }}
                  >
                    <ListItemIcon>
                      <Iconify
                        icon="solar:download-minimalistic-linear"
                        width={16}
                      />
                    </ListItemIcon>
                    <ListItemText primary="Export" />
                  </MenuItem>
                )}
              </Menu>
            </>
          )}

          <DisplayPanel
            anchorEl={displayAnchor}
            open={Boolean(displayAnchor)}
            onClose={() => setDisplayAnchor(null)}
            mode={mode}
            viewMode={viewMode}
            onViewModeChange={onViewModeChange}
            agentGraphEnabled={agentGraphEnabled}
            columns={columns}
            onColumnVisibilityChange={onColumnVisibilityChange}
            onAutoSize={onAutoSize}
            autoSizeAllCols={autoSizeAllCols}
            onAddCustomColumn={onAddCustomColumn}
            cellHeight={cellHeight}
            setCellHeight={setCellHeight}
            hasEvalFilter={hasEvalFilter}
            onToggleEvalFilter={onToggleEvalFilter}
            showEvalToggle={showEvalToggle}
            showErrors={showErrors}
            onToggleErrors={onToggleErrors}
            showNonAnnotated={showNonAnnotated}
            onToggleNonAnnotated={onToggleNonAnnotated}
            groupBy={groupBy}
            onGroupByChange={onGroupByChange}
            hiddenGroupByOptions={hiddenGroupByOptions}
            onCompareToggle={onCompareToggle}
            isCompareActive={isGraphCompareActive}
            compareDisabledReason={compareDisabledReason}
            onResetView={onResetView}
            onSetDefaultView={isViewer ? undefined : onSetDefaultView}
            setDefaultDisabledReason={
              isViewer && onSetDefaultView
                ? viewerCant("save or share views")
                : setDefaultDisabledReason
            }
            setDefaultLabel={setDefaultLabel}
            onSaveAsNewView={isViewer ? undefined : onSaveAsNewView}
            isSimulator={isSimulator}
            excludeSimulationCalls={excludeSimulationCalls}
            onToggleSimulationCalls={onToggleSimulationCalls}
          />

          {showBulkExport && (
            <Popover
              keepMounted
              open={Boolean(exportAnchor)}
              anchorEl={exportAnchor}
              onClose={() => setExportAnchor(null)}
              anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
              transformOrigin={{ vertical: "top", horizontal: "right" }}
              slotProps={{
                paper: {
                  sx: { mt: 0.5, p: 1.5, borderRadius: "8px", width: 320 },
                },
              }}
            >
              <ObserveExport
                projectId={bulkExport.projectId}
                rowType={bulkExport.rowType}
                filters={bulkExport.filters}
                attributeKeys={bulkExport.attributeKeys}
                bookmarkedOnly={bulkExport.bookmarkedOnly}
                topic={bulkExport.topic}
                compact
                onOpenDialog={() => setExportAnchor(null)}
              />
            </Popover>
          )}

          {/* Evaluate: ask AI a question about a sample or every row in
              view, find patterns with Insights, or run saved evaluators. */}
          {!oneRowTraceToolbar && (
            <EvaluateMenu
              unit={askUnit}
              onAsk={canAsk ? onInstantEval : undefined}
              onFindPatterns={canAsk && !isSpansView ? onInsights : undefined}
              onAddEvaluators={onAddEvals && handleAddEvals}
              topicsHref={topicsHref}
              count={rowCount}
              addEvaluatorsDisabledReason={addEvalsDisabledReason}
              onScoreAnalytics={onScoreAnalytics}
            />
          )}
          {!oneRowTraceToolbar && endActions}

          {oneRowTraceToolbar && (
            <>
              {/* A labelled More: it opens the Trace list options sheet
                  (date range, grouping, Bookmarked, Display, Evaluate). */}
              <Button
                ref={moreButtonRef}
                variant="outlined"
                size="small"
                aria-label="More view actions"
                aria-haspopup="dialog"
                aria-expanded={sheetOpen ? "true" : "false"}
                onClick={() => setSheetOpen(true)}
                startIcon={
                  bookmarkedOnly || canSaveView ? (
                    <Badge variant="dot" color="primary" overlap="circular">
                      <Iconify icon="solar:menu-dots-bold" width={14} />
                    </Badge>
                  ) : (
                    <Iconify icon="solar:menu-dots-bold" width={14} />
                  )
                }
                sx={{
                  ...pillSx,
                  ...PHONE_PILL,
                  flexShrink: 0,
                  whiteSpace: "nowrap",
                  bgcolor:
                    sheetOpen || displayAnchor
                      ? "action.hover"
                      : "background.paper",
                }}
              >
                More
              </Button>
              {phoneSheet}
            </>
          )}
        </>
      )}

      {/* Filter Panel (popover). Mounted outside the selection branch: the
          filter chips, the chip-strip "+" and the compare graphs' Filter
          buttons open it through externalFilterAnchor while rows are
          selected too. With no external anchor it stays closed while the
          bulk actions bar hides the Filter button (filterButtonEl is null). */}
      <TraceFilterPanel
        anchorEl={externalFilterAnchor || filterButtonEl}
        open={isFilterOpen && Boolean(externalFilterAnchor || filterButtonEl)}
        onClose={onFilterToggle}
        currentFilters={panelFilters}
        skillPickerWindow={skillValueRange}
        filterFields={panelFilterFields}
        tab={effectiveFilterTab}
        isSimulator={isSimulator}
        isSpansView={isSpansView}
        source={filterValueSource}
        propertyNamespace={propertyNamespace}
        attributeSource={attributeSource}
        projectId={projectId}
        allowWorkspaceScope={allowWorkspaceScope}
        onClear={clearPanelFilters}
        onApply={(newFilters) => {
          setAppliedPanelFilters(newFilters);
          const keptFilters = (graphFilters || []).filter(hasNoPanelRow);
          // Removing the last ordinary row must not remove content search or
          // a score a link asked for. Explicit Clear all goes through onClear.
          const apiFilters = [
            ...panelRowsToApiFilters(newFilters || []),
            ...keptFilters,
          ];
          if (apiFilters.length === 0) {
            clearPanelFilters();
            return;
          }
          // Route to correct handler based on which graph's filter was clicked
          if (filterTarget === "compare" && onApplyCompareExtraFilters) {
            onApplyCompareExtraFilters(apiFilters);
          } else {
            onApplyExtraFilters?.(apiFilters);
          }
        }}
      />
    </Stack>
  );

  if (portalTarget && !inline) {
    return createPortal(toolbarContent, portalTarget);
  }
  return toolbarContent;
};

// One end of an ISO `{from, to}` range, as observeRange returns it.
const isoInstant = PropTypes.string.isRequired;

ObserveToolbar.propTypes = {
  mode: PropTypes.oneOf(["traces", "sessions", "users"]),
  projectId: PropTypes.string,
  allowWorkspaceScope: PropTypes.bool,
  inline: PropTypes.bool,
  dateLabel: PropTypes.string,
  dateFilter: PropTypes.object,
  setDateFilter: PropTypes.func,
  inputOutputSearch: PropTypes.string,
  inputOutputSearchScope: PropTypes.string,
  inputOutputSearchTarget: PropTypes.oneOf(["primary", "compare"]),
  onInputOutputSearchChange: PropTypes.func,
  skillPickerWindow: PropTypes.shape({ from: isoInstant, to: isoInstant }),
  hasActiveFilter: PropTypes.bool,
  activeFilterCount: PropTypes.number,
  canSaveView: PropTypes.bool,
  onSaveView: PropTypes.func,
  saveViewLabel: PropTypes.string,
  isSavingView: PropTypes.bool,
  isFilterOpen: PropTypes.bool,
  onFilterToggle: PropTypes.func,
  filters: PropTypes.array,
  setFilters: PropTypes.func,
  filterDefinition: PropTypes.array,
  defaultFilter: PropTypes.object,
  columns: PropTypes.array,
  onColumnVisibilityChange: PropTypes.func,
  setColumns: PropTypes.func,
  onAutoSize: PropTypes.func,
  autoSizeAllCols: PropTypes.bool,
  onAddCustomColumn: PropTypes.func,
  cellHeight: PropTypes.string,
  setCellHeight: PropTypes.func,
  viewMode: PropTypes.string,
  onViewModeChange: PropTypes.func,
  agentGraphEnabled: PropTypes.bool,
  hasEvalFilter: PropTypes.bool,
  onToggleEvalFilter: PropTypes.func,
  showEvalToggle: PropTypes.bool,
  showErrors: PropTypes.bool,
  onToggleErrors: PropTypes.func,
  showNonAnnotated: PropTypes.bool,
  bookmarkedOnly: PropTypes.bool,
  onToggleBookmarked: PropTypes.func,
  onToggleNonAnnotated: PropTypes.func,
  groupBy: PropTypes.string,
  hiddenGroupByOptions: PropTypes.arrayOf(PropTypes.string),
  onGroupByChange: PropTypes.func,
  rowCount: PropTypes.number,
  onCompareToggle: PropTypes.func,
  isCompareActive: PropTypes.bool,
  compareDisabledReason: PropTypes.string,
  selectedCount: PropTypes.number,
  selectedCountIsLowerBound: PropTypes.bool,
  allMatching: PropTypes.bool,
  onClearSelection: PropTypes.func,
  onBulkAction: PropTypes.func,
  bulkActions: PropTypes.array,
  onAddEvals: PropTypes.func,
  onInstantEval: PropTypes.func,
  onInsights: PropTypes.func,
  onScoreAnalytics: PropTypes.func,
  bulkExport: PropTypes.shape({
    projectId: PropTypes.string,
    rowType: PropTypes.oneOf(["traces", "spans", "sessions"]).isRequired,
    filters: PropTypes.array,
    attributeKeys: PropTypes.arrayOf(PropTypes.string),
    bookmarkedOnly: PropTypes.bool,
    topic: PropTypes.string,
  }),
  isSimulator: PropTypes.bool,
  excludeSimulationCalls: PropTypes.bool,
  onToggleSimulationCalls: PropTypes.func,
  onApplyExtraFilters: PropTypes.func,
  onClearExtraFilters: PropTypes.func,
  onClearCompareExtraFilters: PropTypes.func,
  filterFields: PropTypes.array,
  tab: PropTypes.oneOf(["trace", "spans", "voiceCalls"]),
  graphFilters: PropTypes.array,
  onResetView: PropTypes.func,
  onSetDefaultView: PropTypes.func,
  setDefaultDisabledReason: PropTypes.string,
  setDefaultLabel: PropTypes.string,
  onSaveAsNewView: PropTypes.func,
  externalFilterAnchor: PropTypes.any,
  filterTarget: PropTypes.string,
  onApplyCompareExtraFilters: PropTypes.func,
  isSpansView: PropTypes.bool,
  endActions: PropTypes.node,
};

export default React.memo(ObserveToolbar);
