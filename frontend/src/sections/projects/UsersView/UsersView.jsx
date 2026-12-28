import React, {
  lazy,
  Suspense,
  useCallback,
  useDeferredValue,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { useParams, useLocation, useNavigate } from "react-router";
import { Helmet } from "react-helmet-async";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { useAuthContext } from "src/auth/hooks";
import { endpoints } from "src/utils/axios";
import { useObserveHeader } from "src/sections/project/context/ObserveHeaderContext";
import {
  ATTRIBUTE_KEY_BUDGET,
  hydrateStoredFilterList,
} from "src/api/contracts/filter-contract";
import {
  classifySavedViewError,
  useGetSavedViews,
  useGetWorkspaceSavedViews,
  useRefreshSavedViews,
  useUpdateSavedView,
  useUpdateWorkspaceSavedView,
} from "src/api/project/saved-views";
import ConflictDialog from "src/components/observe-tabs/ConflictDialog";
import { useLoadedSavedView } from "../LLMTracing/useLoadedSavedView";
import { enqueueSnackbar } from "notistack";

const USERS_TAB_TYPE = "users";

// Shared observe components
import ObserveToolbar from "../LLMTracing/ObserveToolbar";
import FilterChips from "../LLMTracing/FilterChips";
import CustomColumnDialog from "../LLMTracing/CustomColumnDialog";
import {
  filterSupportedUsersAttributes,
  filterSupportedUsersCustomColumns,
  isUnsupportedUsersAttributeKey,
} from "./userAttributeFilter";
import { useLLMTracingFilters } from "../LLMTracing/useLLMTracingFilters";
import { isCreatedAtFilter } from "../LLMTracing/GraphSection/graphFilterUtils";
import {
  reorderColumns,
  columnStateToOrder,
  isColumnOrderDirty,
} from "../LLMTracing/savedViewColumns";
import { savedViewStorageKeys } from "../LLMTracing/savedViewStorage";
import ColumnConfigureDropDown from "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown";

// Lazy-load graph
const CompareGraphPair = lazy(
  () => import("../LLMTracing/GraphSection/CompareGraphPair"),
);

// Instant eval / Insights
import OpenTopicsButton from "src/sections/insights-hub/OpenTopicsButton";
import { askLink, insightsReportLink } from "../observeHandoff";
import { USER_FILTER_FIELDS } from "../observeFilterConfig";
import { dateLabel, viewSeed } from "../observeScope";

// User-specific
import useUsersStore from "./Store/usersStore";
import { buildUsersRequestFilters, getUsersColumnConfig } from "./common";
import UsersGrid from "./UsersGrid";
import { sanitizeUserColumnState } from "./userSortContract";
import UsersEmptyScreen from "./UsersEmptyScreen";
import { useShallow } from "zustand/react/shallow";
import { dateFilterEqual, filtersContentEqual } from "../saved-view-utils";
import { resolvePresetDateFilter } from "../timeWindowPresets";
import { useCursorAttributeInventory } from "../LLMTracing/useCursorAttributeInventory";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  DEFAULT_OBSERVE_LIST_DATE_OPTION,
  getDefaultObserveListDateRangeForMode,
} from "../dateRangeDefaults";
import {
  startObserveDateRangeTimer,
  startObserveFilterTimer,
} from "../LLMTracing/observeActionTimers";

// Default filter and date range
const defaultFilterBase = [
  {
    column_id: "",
    filter_config: { filter_type: "", filter_op: "", filter_value: "" },
  },
];

const getDefaultDateRange = () => getDefaultObserveListDateRangeForMode(false);

// "Past 7D", "Today", "Custom range": the toolbar's words for the date.
export const getDateLabel = (dateFilter) =>
  dateLabel(dateFilter?.dateOption || DEFAULT_OBSERVE_LIST_DATE_OPTION);

const noopExtraProperties = () => ({});

const UsersView = ({
  savedViewApiRef = null,
  // Optional override for activeViewConfig — used by callers (e.g. UserList)
  // that don't wrap UsersView in ObserveHeaderProvider but still want
  // canSaveView to reflect divergence from a saved view's baseline.
  activeViewConfig: activeViewConfigProp,
}) => {
  const { observeId } = useParams();
  // Cross-project page (no project in the route): rows carry a Project column.
  const includeProject = !observeId;
  const { currentWorkspaceId } = useWorkspace();
  const { user } = useAuthContext();
  const location = useLocation();
  const navigate = useNavigate();
  const isObservePath = location.pathname.includes("observe");

  const {
    clearSelection,
    resetStore,
    gridApi,
    columns,
    setColumns,
    updateColumnVisibility,
    addCustomColumns,
    removeCustomColumns,
    openCustomColumnDialog,
    setOpenCustomColumnDialog,
    searchQuery,
    sortParams,
  } = useUsersStore(
    useShallow((state) => ({
      clearSelection: state.clearSelection,
      resetStore: state.resetStore,
      gridApi: state.gridApi,
      columns: state.columns,
      setColumns: state.setColumns,
      updateColumnVisibility: state.updateColumnVisibility,
      addCustomColumns: state.addCustomColumns,
      removeCustomColumns: state.removeCustomColumns,
      openCustomColumnDialog: state.openCustomColumnDialog,
      setOpenCustomColumnDialog: state.setOpenCustomColumnDialog,
      searchQuery: state.searchQuery,
      sortParams: state.sortParams,
    })),
  );

  // --- Column visibility popover anchor ---
  const [columnConfigureAnchor, setColumnConfigureAnchor] = useState(null);
  const openColumnConfigure = Boolean(columnConfigureAnchor);

  // --- Auto-size columns (mirrors SessionsView / LLMTracingView) ---
  const [autoSizeAllCols, setAutoSizeAllCols] = useState(false);
  const handleAutoSize = useCallback(() => {
    if (!gridApi) return;
    const allColumnIds = [];
    gridApi.getColumnDefs()?.forEach((column) => {
      if (column?.field) allColumnIds.push(column.field);
    });
    if (!autoSizeAllCols) {
      setAutoSizeAllCols(true);
      gridApi.autoSizeColumns(allColumnIds, false);
    } else {
      setAutoSizeAllCols(false);
      gridApi.sizeColumnsToFit();
    }
  }, [gridApi, autoSizeAllCols]);

  // --- Cursor-backed attributes for custom columns ---
  const [customAttributeSearch, setCustomAttributeSearch] = useState("");
  const preservedCustomAttributeKeys = useMemo(
    () =>
      (columns || [])
        .filter((column) => column?.groupBy === "Custom Columns")
        .map((column) => column.id)
        .filter((key) => Boolean(key) && !isUnsupportedUsersAttributeKey(key)),
    [columns],
  );
  const { attributes, inventoryControlProps } = useCursorAttributeInventory({
    projectId: observeId,
    workspaceScope: !observeId,
    workspaceScopeKey: currentWorkspaceId,
    discoveryMode: "eval_mapping",
    search: customAttributeSearch,
    preservedKeys: preservedCustomAttributeKeys,
    enabled: openCustomColumnDialog && Boolean(observeId || currentWorkspaceId),
  });
  const selectableAttributes = useMemo(
    () => filterSupportedUsersAttributes(attributes),
    [attributes],
  );

  // --- Observe header refresh wiring (TH-4023) ---
  // Expose a refresh callback to the shared ObserveHeader so the refresh
  // button in the header triggers an ag-grid serverSide refresh on this
  // Users tab.
  const {
    setHeaderConfig,
    activeViewConfig: activeViewConfigCtx,
    setActiveViewConfig,
    registerGetViewConfig,
  } = useObserveHeader();
  // Prefer prop (set by UserList for /dashboard/users) over context
  // (set by ObservePage for the Users fixed tab).
  const activeViewConfig = activeViewConfigProp ?? activeViewConfigCtx;

  const usersGridRef = useRef(null);
  const refreshUsers = useCallback(() => usersGridRef.current?.refresh(), []);

  // --- Filter & date state ---
  const defaultDateFilter = useMemo(() => getDefaultDateRange(), []);

  const { filters, setFilters, validatedFilters, setDateFilter, dateFilter } =
    useLLMTracingFilters(
      defaultFilterBase,
      defaultDateFilter,
      "userFilter",
      "userDateFilter",
      [],
      noopExtraProperties,
    );

  // --- Extra filters from TraceFilterPanel (popover) ---
  const [extraFilters, setExtraFilters] = useState([]);
  const [isFilterOpen, setIsFilterOpen] = useUrlState("userFilterOpen", false);
  // Anchor for the filter popover when opened via the chip-row `+` or
  // by clicking an existing chip. Null falls back to the toolbar Filter
  // button (handled by ObserveToolbar).
  const [externalFilterAnchor, setExternalFilterAnchor] = useState(null);

  const hasActiveFilter = extraFilters.length > 0;

  // --- Display panel state ---
  const [showErrors, setShowErrors] = useUrlState("userShowErrors", false);
  const [showNonAnnotated, setShowNonAnnotated] = useUrlState(
    "userShowNonAnnotated",
    false,
  );
  const [hasEvalFilter, setHasEvalFilter] = useUrlState(
    "userHasEvalFilter",
    false,
  );
  const [showCompare, setShowCompare] = useUrlState("userShowCompare", false);
  const [compareDateFilter, setCompareDateFilter] = useState(defaultDateFilter);
  const [compareExtraFilters, setCompareExtraFilters] = useState([]);
  const [filterTarget, setFilterTarget] = useState("primary");

  const handleCompareFilterToggle = useCallback(
    (e, target = "primary") => {
      if (isFilterOpen && filterTarget === target) {
        setIsFilterOpen(false);
        setExternalFilterAnchor(null);
      } else {
        setFilterTarget(target);
        setExternalFilterAnchor(e?.currentTarget || null);
        setIsFilterOpen(true);
      }
    },
    [filterTarget, isFilterOpen, setIsFilterOpen],
  );

  // Combine canonical filter arrays. Both sources already use the API shape.
  const finalFilters = useMemo(() => {
    if (!extraFilters.length) return validatedFilters;
    return [...validatedFilters, ...extraFilters];
  }, [validatedFilters, extraFilters]);

  const compareFinalFilters = useMemo(() => {
    const base = validatedFilters.filter((f) => !isCreatedAtFilter(f));
    if (!compareExtraFilters.length) return base;
    return [...base, ...compareExtraFilters];
  }, [validatedFilters, compareExtraFilters]);

  // --- Instant eval / Insights ---
  // Both ask about exactly the users the grid lists (UsersGrid sends
  // buildUsersRequestFilters(finalFilters), date window included).
  // Both open with the view's date preset and filters, editable there.
  const userViewSeed = useMemo(
    () =>
      viewSeed({
        unit: "users",
        filters: buildUsersRequestFilters(finalFilters),
        dateFilter,
        search: searchQuery,
      }),
    [finalFilters, dateFilter, searchQuery],
  );
  // Evaluate → Ask a question: the Ask page, about the users in view.
  const openAsk = useCallback(() => {
    navigate(askLink(observeId, userViewSeed));
  }, [observeId, userViewSeed, navigate]);
  const openInsights = useCallback(() => {
    navigate(insightsReportLink(observeId, userViewSeed));
  }, [observeId, userViewSeed, navigate]);
  // --- Row height ---
  const [cellHeight, setCellHeight] = useUrlState("userCellHeight", "Short");

  // --- Grid state ---
  const [hasData, setHasData] = useState(null);
  const [isLoading, setIsLoading] = useState(true);
  const [searchState, setSearchState] = useState("loading");

  // Pass finalFilters into the users store so UsersGrid can use them.
  // UsersGrid mounts only once the store holds them: its first datasource
  // would otherwise query the store's placeholder, with no date window.
  const [storeHasFilters, setStoreHasFilters] = useState(false);
  useEffect(() => {
    useUsersStore.setState({ filters: finalFilters });
    setStoreHasFilters(true);
  }, [finalFilters]);

  const resetUserFilters = useCallback(() => {
    setExtraFilters([]);
    setCompareExtraFilters([]);
  }, []);

  const prevObserveIdRef = useRef(observeId);
  useEffect(() => {
    if (prevObserveIdRef.current !== observeId) {
      prevObserveIdRef.current = observeId;
      resetUserFilters();
    }
  }, [observeId, resetUserFilters]);

  // Must live after finalFilters so the export button sees the current filter set.
  // search + sort ride along too, so the CSV matches a searched/sorted grid.
  useEffect(() => {
    setHeaderConfig((prev) => ({
      ...prev,
      text: "Users",
      filterUsers: finalFilters,
      searchUsers: searchQuery,
      sortUsers: sortParams,
      refreshData: refreshUsers,
      resetFilters: resetUserFilters,
    }));
  }, [
    refreshUsers,
    finalFilters,
    searchQuery,
    sortParams,
    resetUserFilters,
    setHeaderConfig,
  ]);

  // Saved-view api — populates a ref the parent UsersPageTabBar drives.
  const getConfig = useCallback(() => {
    const visibleColumns = (columns || []).reduce((acc, col) => {
      acc[col.id] = col.isVisible !== false;
      return acc;
    }, {});
    // columnState lives inside `display` because the backend serializer
    // whitelists `display` for arbitrary sub-keys (no top-level columnState).
    const rawColumnState = gridApi?.getColumnState?.() ?? undefined;
    const columnState = rawColumnState
      ? sanitizeUserColumnState(rawColumnState)
      : undefined;
    // customColumns separately: AG Grid won't recreate them from columnState
    // alone since the backend doesn't know about custom cols.
    const customColumns = (columns || []).filter(
      (c) => c.groupBy === "Custom Columns",
    );
    return {
      display: {
        cellHeight,
        showCompare,
        showErrors,
        showNonAnnotated,
        hasEvalFilter,
        dateFilter,
        visibleColumns,
        ...(columnState ? { columnState } : {}),
        ...(customColumns.length > 0 ? { customColumns } : {}),
      },
      extra_filters: extraFilters || [],
      ...(showCompare
        ? {
            compare_date_filter: compareDateFilter,
            compare_extra_filters: compareExtraFilters || [],
          }
        : {}),
    };
  }, [
    columns,
    cellHeight,
    showCompare,
    showErrors,
    showNonAnnotated,
    hasEvalFilter,
    extraFilters,
    dateFilter,
    compareDateFilter,
    compareExtraFilters,
    gridApi,
  ]);

  // Drained when gridApi becomes available (saved view arrived before grid mount).
  const pendingColumnStateRef = useRef(null);
  // Saved visibility queued when `columns` isn't loaded yet at load; the
  // [columns] effect re-applies it once they land (else it never hydrates).
  const pendingVisibilityRef = useRef(null);
  // Armed on switch-to-default; the [columns] effect resets order to the default.
  const pendingDefaultReorderRef = useRef(false);

  const displayStorageKey = savedViewStorageKeys(
    user?.id,
    currentWorkspaceId,
    observeId ?? "workspace",
    null,
    "users",
  ).display;

  // hydratedKeyRef gates the hydrate to once per project. The columns gate
  // below ensures UsersGrid's schema seed has landed first — without it,
  // addCustomColumns would race the seed and the customs would be wiped.
  const hydratedKeyRef = useRef(null);
  // Skips the save effect's next fire after a hydrate so the pre-hydrate
  // closure can't overwrite what we just loaded.
  const skipNextSaveRef = useRef(false);
  useEffect(() => {
    if (!displayStorageKey || activeViewTabId) return;
    if (!columns || columns.length === 0) return;
    if (hydratedKeyRef.current === displayStorageKey) return;
    hydratedKeyRef.current = displayStorageKey;
    try {
      const raw = localStorage.getItem(displayStorageKey);
      if (!raw) return;
      skipNextSaveRef.current = true;
      const saved = JSON.parse(raw);
      if (saved.cellHeight) setCellHeight(saved.cellHeight);
      if (typeof saved.showErrors === "boolean")
        setShowErrors(saved.showErrors);
      if (typeof saved.showNonAnnotated === "boolean") {
        setShowNonAnnotated(saved.showNonAnnotated);
      }
      if (typeof saved.hasEvalFilter === "boolean") {
        setHasEvalFilter(saved.hasEvalFilter);
      }
      if (saved.visibleColumns && typeof saved.visibleColumns === "object") {
        updateColumnVisibility(saved.visibleColumns);
      }
      const supportedSavedCustomColumns = filterSupportedUsersCustomColumns(
        saved.customColumns,
      );
      if (supportedSavedCustomColumns.length > 0) {
        addCustomColumns(supportedSavedCustomColumns);
      }
    } catch {
      /* ignore corrupted localStorage */
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [columns, displayStorageKey]);

  // Default tab only — saved views own their persistence via the explicit
  // Save view button.
  useEffect(() => {
    if (!displayStorageKey || activeViewTabId) return;
    if (hydratedKeyRef.current !== displayStorageKey) return;
    if (skipNextSaveRef.current) {
      skipNextSaveRef.current = false;
      return;
    }
    const visibleColumns = (columns || []).reduce((acc, col) => {
      acc[col.id] = col.isVisible !== false;
      return acc;
    }, {});
    const customColumns = (columns || []).filter(
      (c) => c.groupBy === "Custom Columns",
    );
    const payload = {
      cellHeight,
      showErrors,
      showNonAnnotated,
      hasEvalFilter,
      visibleColumns,
      ...(customColumns.length > 0 ? { customColumns } : {}),
    };
    try {
      localStorage.setItem(displayStorageKey, JSON.stringify(payload));
    } catch {
      /* quota exceeded */
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    displayStorageKey,
    columns,
    cellHeight,
    showErrors,
    showNonAnnotated,
    hasEvalFilter,
  ]);

  const applyConfig = useCallback(
    (config) => {
      if (!config) {
        // Reset to defaults
        setExtraFilters([]);
        setCellHeight("Short");
        setShowCompare(false);
        setShowErrors(false);
        setShowNonAnnotated(false);
        setHasEvalFilter(false);
        setDateFilter(getDefaultDateRange());
        setCompareDateFilter(getDefaultDateRange());
        setCompareExtraFilters([]);
        pendingColumnStateRef.current = null;
        const currentCustomIds = (columns || [])
          .filter((c) => c.groupBy === "Custom Columns")
          .map((c) => c.id);
        if (currentCustomIds.length > 0) {
          removeCustomColumns(currentCustomIds);
        }
        const defaultsVisibility = (
          getUsersColumnConfig({ includeProject }) || []
        ).reduce((acc, col) => {
          acc[col.field] = col.hide === undefined ? true : !col.hide;
          return acc;
        }, {});
        if (Object.keys(defaultsVisibility).length > 0) {
          updateColumnVisibility(defaultsVisibility);
        }
        if (gridApi?.resetColumnState) gridApi.resetColumnState();
        // Re-hydrate from localStorage — the mount hydrate is keyed on
        // displayStorageKey and won't re-fire on a same-project saved-view
        // → default transition.
        try {
          const raw = displayStorageKey
            ? localStorage.getItem(displayStorageKey)
            : null;
          if (raw) {
            skipNextSaveRef.current = true;
            const saved = JSON.parse(raw);
            if (saved.cellHeight) setCellHeight(saved.cellHeight);
            if (typeof saved.showErrors === "boolean") {
              setShowErrors(saved.showErrors);
            }
            if (typeof saved.showNonAnnotated === "boolean") {
              setShowNonAnnotated(saved.showNonAnnotated);
            }
            if (typeof saved.hasEvalFilter === "boolean") {
              setHasEvalFilter(saved.hasEvalFilter);
            }
            if (
              saved.visibleColumns &&
              typeof saved.visibleColumns === "object"
            ) {
              updateColumnVisibility(saved.visibleColumns);
            }
            const supportedSavedCustomColumns =
              filterSupportedUsersCustomColumns(saved.customColumns);
            if (supportedSavedCustomColumns.length > 0) {
              addCustomColumns(supportedSavedCustomColumns);
            }
          }
        } catch {
          /* ignore corrupted localStorage */
        }
        return;
      }
      const display = config.display || {};
      if (display.cellHeight) setCellHeight(display.cellHeight);
      setShowCompare(Boolean(display.showCompare));
      if (typeof display.showErrors === "boolean")
        setShowErrors(display.showErrors);
      if (typeof display.showNonAnnotated === "boolean")
        setShowNonAnnotated(display.showNonAnnotated);
      if (typeof display.hasEvalFilter === "boolean")
        setHasEvalFilter(display.hasEvalFilter);
      // Strip pre-existing customs so view → view doesn't stack, and
      // default → view doesn't leak default-tab customs into the saved view.
      const existingCustomIds = (columns || [])
        .filter((c) => c.groupBy === "Custom Columns")
        .map((c) => c.id);
      if (existingCustomIds.length > 0) {
        removeCustomColumns(existingCustomIds);
      }
      const savedCustomCols = filterSupportedUsersCustomColumns(
        display.customColumns,
      );
      if (savedCustomCols.length > 0) {
        addCustomColumns(savedCustomCols);
      }
      if (display.visibleColumns) {
        if (columns?.length) {
          updateColumnVisibility(display.visibleColumns);
        } else {
          // Grid columns not loaded yet — re-apply once they land.
          pendingVisibilityRef.current = display.visibleColumns;
        }
      }
      if (
        Array.isArray(display.columnState) &&
        display.columnState.length > 0
      ) {
        const columnState = sanitizeUserColumnState(display.columnState);
        // Defer columnState when custom cols are being added — AG Grid's
        // columnDefs prop only flips next render, so applying this tick
        // would drop entries for the custom colIds. Drained by the
        // `columns` effect once the store update propagates.
        if (savedCustomCols.length > 0) {
          pendingColumnStateRef.current = columnState;
        } else if (gridApi?.applyColumnState) {
          gridApi.applyColumnState({
            state: columnState,
            applyOrder: true,
          });
          // Bake order into the array too (applyColumnState is clobbered on rebuild).
          setColumns(reorderColumns(columns, columnStateToOrder(columnState)));
        } else {
          pendingColumnStateRef.current = columnState;
        }
      }
      if (Array.isArray(config.extra_filters)) {
        setExtraFilters(hydrateStoredFilterList(config.extra_filters));
      }
      if (display.dateFilter) {
        setDateFilter(display.dateFilter);
      }
      if (config.compare_date_filter) {
        setCompareDateFilter(
          resolvePresetDateFilter(config.compare_date_filter),
        );
      } else {
        setCompareDateFilter(getDefaultDateRange());
      }
      setCompareExtraFilters(
        hydrateStoredFilterList(config.compare_extra_filters),
      );
    },
    [
      setCellHeight,
      setShowCompare,
      setShowErrors,
      setShowNonAnnotated,
      setHasEvalFilter,
      setDateFilter,
      setCompareDateFilter,
      setCompareExtraFilters,
      setExtraFilters,
      updateColumnVisibility,
      addCustomColumns,
      removeCustomColumns,
      setColumns,
      columns,
      gridApi,
      displayStorageKey,
      includeProject,
    ],
  );

  // Drains pendingColumnStateRef on two triggers: gridApi becoming
  // available, or `columns` changing (custom cols just landed → AG Grid
  // columnDefs prop updated → safe to apply state for the custom colIds).
  useEffect(() => {
    // Saved visibility queued before columns loaded — apply now they're here.
    if (pendingVisibilityRef.current && columns?.length) {
      updateColumnVisibility(pendingVisibilityRef.current);
      pendingVisibilityRef.current = null;
    }
    if (gridApi?.applyColumnState && pendingColumnStateRef.current) {
      const order = columnStateToOrder(pendingColumnStateRef.current);
      gridApi.applyColumnState({
        state: pendingColumnStateRef.current,
        applyOrder: true,
      });
      pendingColumnStateRef.current = null;
      // Bake order into the array too (applyColumnState is clobbered on rebuild).
      setColumns(reorderColumns(columns, order));
    }
  }, [gridApi, columns, setColumns, updateColumnVisibility]);

  // After switch-to-default, reset order to the config default (the view's order
  // was baked into the store); disarms at the fixpoint so manual drags persist.
  useEffect(() => {
    if (!pendingDefaultReorderRef.current) return;
    const canonical = (getUsersColumnConfig({ includeProject }) || []).map(
      (c) => c.field,
    );
    const next = reorderColumns(columns, canonical);
    if (next !== columns) setColumns(next);
    else pendingDefaultReorderRef.current = false;
  }, [columns, setColumns, includeProject]);

  // Keep the ref's handles in sync with the latest closures
  useEffect(() => {
    if (savedViewApiRef) {
      savedViewApiRef.current = { getConfig, applyConfig };
    }
  }, [savedViewApiRef, getConfig, applyConfig]);

  // "Save view" surfaces only on a custom saved-view tab when the live state
  // diverges from its saved baseline. User saved-view metadata lives in
  // `display`; filter lists are first-class top-level config keys.
  const canSaveView = useMemo(() => {
    if (!activeViewConfig) return false;

    const baselineDisplay = activeViewConfig.display || {};
    const baselineExtraFilters = hydrateStoredFilterList(
      activeViewConfig.extra_filters,
    );

    // The `actions` column is an always-present UI column (not user data); its
    // visibility/position must not count toward "modified" (TH-6119).
    const comparableColumns = (columns || []).filter(
      (c) => c?.id !== "actions",
    );

    if (!filtersContentEqual(extraFilters, baselineExtraFilters)) return true;
    if (!dateFilterEqual(dateFilter, baselineDisplay.dateFilter)) return true;
    if (
      baselineDisplay.cellHeight !== undefined &&
      baselineDisplay.cellHeight !== cellHeight
    ) {
      return true;
    }
    if (Boolean(baselineDisplay.showCompare) !== Boolean(showCompare)) {
      return true;
    }
    if (showCompare) {
      const baselineCompareDate =
        activeViewConfig.compare_date_filter ?? defaultDateFilter;
      if (!dateFilterEqual(compareDateFilter, baselineCompareDate)) {
        return true;
      }
      const baselineCompareExtraFilters = hydrateStoredFilterList(
        activeViewConfig.compare_extra_filters,
      );
      if (
        !filtersContentEqual(compareExtraFilters, baselineCompareExtraFilters)
      ) {
        return true;
      }
    }
    if (
      baselineDisplay.showErrors !== undefined &&
      baselineDisplay.showErrors !== showErrors
    ) {
      return true;
    }
    if (
      baselineDisplay.showNonAnnotated !== undefined &&
      baselineDisplay.showNonAnnotated !== showNonAnnotated
    ) {
      return true;
    }
    if (
      baselineDisplay.hasEvalFilter !== undefined &&
      baselineDisplay.hasEvalFilter !== hasEvalFilter
    ) {
      return true;
    }
    // Column visibility: compare baseline visibleColumns dict against current
    // columns Zustand state. Only check columns the baseline knows about —
    // newly-added columns from a backend schema bump shouldn't mark dirty.
    if (
      baselineDisplay.visibleColumns &&
      typeof baselineDisplay.visibleColumns === "object"
    ) {
      const currentVisibility = comparableColumns.reduce((acc, col) => {
        acc[col.id] = col.isVisible !== false;
        return acc;
      }, {});
      for (const colId of Object.keys(baselineDisplay.visibleColumns)) {
        const baselineVisible = baselineDisplay.visibleColumns[colId];
        const currentVisible = currentVisibility[colId];
        if (
          currentVisible !== undefined &&
          currentVisible !== baselineVisible
        ) {
          return true;
        }
      }
    }
    // Custom cols: order is captured by columnState, so we only diff the set.
    const currentCustomIds = (columns || [])
      .filter((c) => c.groupBy === "Custom Columns")
      .map((c) => c.id)
      .sort();
    const baselineCustomIds = (
      Array.isArray(baselineDisplay.customColumns)
        ? baselineDisplay.customColumns
        : []
    )
      .map((c) => c.id)
      .sort();
    if (currentCustomIds.length !== baselineCustomIds.length) return true;
    for (let i = 0; i < currentCustomIds.length; i += 1) {
      if (currentCustomIds[i] !== baselineCustomIds[i]) return true;
    }
    // Did the user reorder columns (or move the custom-columns group)?
    if (isColumnOrderDirty(comparableColumns, baselineDisplay.columnState)) {
      return true;
    }
    return false;
  }, [
    activeViewConfig,
    extraFilters,
    dateFilter,
    cellHeight,
    showCompare,
    compareDateFilter,
    compareExtraFilters,
    defaultDateFilter,
    showErrors,
    showNonAnnotated,
    hasEvalFilter,
    columns,
  ]);

  const canSaveViewDeferred = useDeferredValue(canSaveView);

  const { mutate: updateSavedView } = useUpdateSavedView(observeId);
  const { mutate: updateWorkspaceSavedView } =
    useUpdateWorkspaceSavedView(USERS_TAB_TYPE);

  const activeViewTabId = useMemo(() => {
    const params = new URLSearchParams(window.location.search);
    const key = isObservePath ? params.get("tab") : params.get("usersTab");
    return key?.startsWith("view-") ? key.slice(5) : null;
  }, [activeViewConfig, isObservePath]);

  const [viewConflict, setViewConflict] = useState(null);
  const { data: projectSavedViews } = useGetSavedViews(
    isObservePath ? observeId : null,
  );
  const { data: workspaceSavedViews } = useGetWorkspaceSavedViews(
    isObservePath ? null : USERS_TAB_TYPE,
  );
  const refreshSavedViews = useRefreshSavedViews(
    isObservePath ? observeId : null,
    isObservePath ? undefined : USERS_TAB_TYPE,
  );
  const { loadedViewRef, activeSavedView } = useLoadedSavedView(
    activeViewTabId,
    isObservePath ? projectSavedViews : workspaceSavedViews,
    { liveRevision: !isObservePath },
  );

  const handleSaveView = useCallback(() => {
    if (!activeViewTabId) return;
    const config = getConfig();
    const mutate = isObservePath ? updateSavedView : updateWorkspaceSavedView;
    mutate(
      {
        id: activeViewTabId,
        config,
        expected_revision: loadedViewRef.current?.revision,
      },
      {
        onSuccess: (response) => {
          loadedViewRef.current =
            response?.data?.result ?? loadedViewRef.current;
          // Refresh context baseline (Observe path) — UserList path's
          // activeViewConfig prop refreshes via the mutation's optimistic
          // setQueryData on the workspace cache.
          setActiveViewConfig(response?.data?.result?.config ?? config);
          enqueueSnackbar("View updated", { variant: "success" });
        },
        onError: (err) => {
          const { kind, current } = classifySavedViewError(err);
          if (kind === "conflict") {
            setViewConflict(current);
          } else {
            enqueueSnackbar(
              kind === "precondition"
                ? "Refresh the page and try again."
                : "Failed to update view",
              { variant: "error" },
            );
          }
        },
      },
    );
  }, [
    activeViewTabId,
    getConfig,
    isObservePath,
    loadedViewRef,
    updateSavedView,
    updateWorkspaceSavedView,
    setActiveViewConfig,
  ]);

  // ObserveTabBar's "+" save flow needs this — without it the save POSTs
  // `config: {}` (TH-4578).
  useEffect(() => {
    registerGetViewConfig(getConfig);
    return () => registerGetViewConfig(null);
  }, [registerGetViewConfig, getConfig]);

  // Deps watch only activeViewConfig — applyConfig's identity changes with
  // columns, and it mutates columns, so keeping it in deps would loop.
  // wasOnSavedViewRef gates the null-branch reset to genuine saved-view →
  // default transitions (not initial mount with no view selected).
  const wasOnSavedViewRef = useRef(false);
  useEffect(() => {
    if (!activeViewConfig) {
      const wasOnSavedView = wasOnSavedViewRef.current;
      wasOnSavedViewRef.current = false;
      if (!wasOnSavedView) return;
      pendingDefaultReorderRef.current = true;
      applyConfig(null);
      return;
    }
    wasOnSavedViewRef.current = true;
    applyConfig(activeViewConfig);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeViewConfig]);

  // Cleanup on unmount
  useEffect(() => {
    return () => {
      clearSelection();
      resetStore();
    };
  }, [clearSelection, resetStore]);

  const shouldShowEmptyLayout =
    hasData === false &&
    !isLoading &&
    searchState === "empty" &&
    !hasActiveFilter;

  // Every state shows either the confirmed empty screen or the grid. A reload
  // of a confirmed-empty page, or a first page paused at the continuation
  // limit (its "Continue search" button lives in the grid), matched neither
  // an enumerated grid state nor the empty screen and left the page blank.
  const shouldShowGrid = !shouldShowEmptyLayout;

  return (
    <>
      {!observeId && (
        <Helmet>
          <title>Users</title>
        </Helmet>
      )}

      {/* ObserveToolbar — portals into tab bar */}
      <ObserveToolbar
        mode="users"
        projectId={observeId}
        allowWorkspaceScope={!observeId}
        // Date
        dateLabel={getDateLabel(dateFilter)}
        dateFilter={dateFilter}
        setDateFilter={(update) => {
          startObserveDateRangeTimer();
          setDateFilter(update);
        }}
        // Filter
        hasActiveFilter={hasActiveFilter}
        canSaveView={canSaveViewDeferred}
        onSaveView={handleSaveView}
        graphFilters={
          filterTarget === "compare" ? compareExtraFilters : extraFilters
        }
        filterTarget={filterTarget}
        isFilterOpen={isFilterOpen}
        externalFilterAnchor={externalFilterAnchor}
        onFilterToggle={() => {
          // Clear any chip-row anchor so the popover re-anchors to the
          // toolbar Filter button on the next open.
          setFilterTarget("primary");
          setExternalFilterAnchor(null);
          setIsFilterOpen(!isFilterOpen);
        }}
        filterFields={USER_FILTER_FIELDS}
        onApplyExtraFilters={(filters) => {
          startObserveFilterTimer("panel", filters?.length ?? 0);
          setExtraFilters(filters);
        }}
        onApplyCompareExtraFilters={(filters) => {
          startObserveFilterTimer("panel", filters?.length ?? 0);
          setCompareExtraFilters(filters);
        }}
        onClearCompareExtraFilters={() => setCompareExtraFilters([])}
        // Columns (Display panel)
        columns={columns}
        onColumnVisibilityChange={(e) => {
          setColumnConfigureAnchor(e?.currentTarget || null);
        }}
        setColumns={setColumns}
        onAutoSize={handleAutoSize}
        autoSizeAllCols={autoSizeAllCols}
        onAddCustomColumn={() => setOpenCustomColumnDialog(true)}
        // Row height
        cellHeight={cellHeight}
        setCellHeight={setCellHeight}
        // Metrics
        showErrors={showErrors}
        onToggleErrors={() => setShowErrors(!showErrors)}
        showNonAnnotated={showNonAnnotated}
        onToggleNonAnnotated={() => setShowNonAnnotated(!showNonAnnotated)}
        hasEvalFilter={hasEvalFilter}
        onToggleEvalFilter={() => setHasEvalFilter(!hasEvalFilter)}
        showEvalToggle
        // Compare
        isCompareActive={showCompare}
        onCompareToggle={() => {
          const next = !showCompare;
          setShowCompare(next);
          if (!next) setFilterTarget("primary");
        }}
        // Group
        groupBy="users"
        onGroupByChange={
          observeId
            ? (key) => {
                switch (key) {
                  case "none":
                  case "trace":
                    navigate(`/dashboard/observe/${observeId}/llm-tracing`);
                    break;
                  case "span": {
                    const params = new URLSearchParams({
                      selectedTab: "spans",
                    });
                    navigate({
                      pathname: `/dashboard/observe/${observeId}/llm-tracing`,
                      search: `?${params}`,
                    });
                    break;
                  }
                  case "sessions":
                    navigate(`/dashboard/observe/${observeId}/sessions`);
                    break;
                  default:
                    break;
                }
              }
            : undefined
        }
        onInstantEval={observeId ? openAsk : undefined}
        onInsights={observeId ? openInsights : undefined}
        // With the Insights hub and Topics on, this project's Topics is a
        // click away, in the toolbar as on Query; the page itself works as
        // it always has.
        endActions={
          observeId ? <OpenTopicsButton projectId={observeId} /> : null
        }
      />

      {/* Filter chips. Inject `display_name` so chips render the column's
          human-readable label instead of the raw snake_case / UUID id. */}
      <FilterChips
        extraFilters={extraFilters.map((f) => ({
          ...f,
          display_name:
            f.display_name ||
            USER_FILTER_FIELDS.find((c) => c.id === f.column_id)?.name,
        }))}
        onRemoveFilter={(idx) => {
          // Chips are keyed by array index, so any removal re-mounts the
          // later chips and invalidates a chip-anchored popover ref.
          setExternalFilterAnchor(null);
          setExtraFilters((prev) => prev.filter((_, i) => i !== idx));
        }}
        onClearAll={() => {
          setExternalFilterAnchor(null);
          setExtraFilters([]);
        }}
        onAddFilter={(anchorEl) => {
          setExternalFilterAnchor(anchorEl || null);
          setIsFilterOpen(true);
        }}
        onChipClick={(_idx, anchorEl) => {
          setExternalFilterAnchor(anchorEl || null);
          setIsFilterOpen(true);
        }}
      />

      {/* Graph — hidden in cross-project mode (no project context to
          aggregate metrics over) */}
      {observeId && (
        <Box sx={{ px: 2 }}>
          <Suspense fallback={null}>
            <CompareGraphPair
              showCompare={showCompare}
              observeId={observeId}
              graphEndpoint={endpoints.project.getUsersAggregateGraphData()}
              defaultMetric="latency"
              primaryGraphLabel="User Metrics"
              trafficLabel="users"
              primaryFilters={finalFilters}
              primaryExtraFilters={extraFilters}
              primaryDateFilter={dateFilter}
              onPrimaryDateFilterChange={(update) => {
                startObserveDateRangeTimer();
                setDateFilter(update);
              }}
              compareFilters={compareFinalFilters}
              compareExtraFilters={compareExtraFilters}
              compareDateFilter={compareDateFilter}
              onCompareDateFilterChange={setCompareDateFilter}
              onCompareFilterToggle={handleCompareFilterToggle}
              hasEvalFilter={hasEvalFilter}
            />
          </Suspense>
        </Box>
      )}

      {/* Content */}
      <Box
        sx={{
          backgroundColor: "background.paper",
          height: "100%",
          display: "flex",
          flexDirection: "column",
          px: 2,
          pt: 1,
        }}
      >
        <Box
          sx={{
            flex: 1,
            display: shouldShowEmptyLayout ? "flex" : "none",
            justifyContent: "center",
          }}
        >
          {shouldShowEmptyLayout && <UsersEmptyScreen />}
        </Box>

        <Box
          sx={{
            flex: 1,
            display: shouldShowGrid ? "flex" : "none",
            flexDirection: "column",
          }}
        >
          {storeHasFilters && (
            <UsersGrid
              ref={usersGridRef}
              setHasData={setHasData}
              setIsLoading={setIsLoading}
              setSearchState={setSearchState}
              hasActiveFilter={hasActiveFilter}
              cellHeight={cellHeight}
              onEditCustomColumns={() => setOpenCustomColumnDialog(true)}
            />
          )}
        </Box>
      </Box>

      {/* Column visibility popover */}
      <ColumnConfigureDropDown
        open={openColumnConfigure}
        onClose={() => setColumnConfigureAnchor(null)}
        anchorEl={columnConfigureAnchor}
        columns={columns}
        setColumns={setColumns}
        onColumnVisibilityChange={updateColumnVisibility}
        useGrouping
      />

      {/* Custom columns dialog */}
      <CustomColumnDialog
        open={openCustomColumnDialog}
        onClose={() => setOpenCustomColumnDialog(false)}
        attributes={selectableAttributes}
        existingColumns={columns}
        onAddColumns={addCustomColumns}
        onRemoveColumns={removeCustomColumns}
        onAttributeSearchChange={setCustomAttributeSearch}
        inventoryControlProps={inventoryControlProps}
        attributeKeyBudget={ATTRIBUTE_KEY_BUDGET}
      />

      <ConflictDialog
        open={Boolean(viewConflict)}
        viewName={activeSavedView?.name}
        onClose={() => setViewConflict(null)}
        onReload={() => {
          loadedViewRef.current = viewConflict;
          setActiveViewConfig(viewConflict?.config ?? null);
          setViewConflict(null);
          refreshSavedViews();
        }}
      />
    </>
  );
};

UsersView.propTypes = {
  savedViewApiRef: PropTypes.shape({ current: PropTypes.any }),
  activeViewConfig: PropTypes.object,
};

export default UsersView;
