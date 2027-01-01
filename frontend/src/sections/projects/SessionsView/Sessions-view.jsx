import { dateRangeText } from "src/components/custom-datepicker/dateRange";
import { Box } from "@mui/material";
import PropTypes from "prop-types";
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
import {
  ATTRIBUTE_KEY_BUDGET,
  hydrateStoredFilterList,
} from "src/api/contracts/filter-contract";

const USER_DETAIL_TAB_TYPE = "user_detail";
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
import { useParams, useNavigate } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { Helmet } from "react-helmet-async";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { useAuthContext } from "src/auth/hooks";
import { useObserveHeader } from "src/sections/project/context/ObserveHeaderContext";
// Shared observe components
import ObserveToolbar from "../LLMTracing/ObserveToolbar";
import FilterChips from "../LLMTracing/FilterChips";
import TopicFilterBar from "src/sections/topics/explore/TopicFilterBar";
import {
  topicParamOf,
  useTopicFilterPending,
} from "src/sections/topics/explore/topicFilterStore";
import { useObserveTopicColumn } from "src/sections/topics/explore/observe/useObserveTopicColumn";
import {
  TOPIC_COLUMN_ID,
  splitTopicVisibility,
  topicColumnEntry,
  withTopicOfList,
  withoutTopicColumn,
} from "src/sections/topics/explore/observe/observeTopicColumn";
import { readTopicFilter } from "src/sections/topics/explore/topicSessionsLink";
import { useTopicFilterMeta } from "src/sections/topics/explore/topicFilterStore";
import { useLLMTracingFilters } from "../LLMTracing/useLLMTracingFilters";
import { buildAddEvalsDraft } from "../LLMTracing/buildAddEvalsDraft";
import SelectAllBanner from "../LLMTracing/SelectAllBanner";
import { getSelectionCountState } from "../LLMTracing/listTotalMetadata";
import {
  isCreatedAtFilter,
  singleProjectIdFromFilters,
} from "../LLMTracing/GraphSection/graphFilterUtils";
import {
  OBSERVE_LINK_FILTER_PARAM,
  toBackendFilters,
} from "../LLMTracing/common";
import { askLink, insightsReportLink } from "../observeHandoff";
import { SESSION_FILTER_FIELDS } from "../observeFilterConfig";
import { viewSeed } from "../observeScope";
import { carryUserDetailDateWindow } from "../UsersView/CrossProjectUserDetailPage/userDetailDateWindow";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import { gateObserveWriteActions } from "../LLMTracing/bulkActionPermissions";
import { savedViewStorageKeys } from "../LLMTracing/savedViewStorage";

// Lazy-load graph
const CompareGraphPair = lazy(
  () => import("../LLMTracing/GraphSection/CompareGraphPair"),
);
const AddToQueueDialog = lazy(
  () =>
    import("src/sections/annotations/queues/components/add-to-queue-dialog"),
);

const SESSION_BULK_ACTIONS = [
  // First, and shown to every organization: an environment-only one builds
  // its tests through its environments, not the legacy Replay.
  {
    id: EVIDENCE_ACTION_ID,
    label: EVIDENCE_COPY.action,
    icon: "solar:test-tube-linear",
  },
  {
    id: REPLAY_ACTION_ID,
    label: "Replay Sessions",
    icon: "solar:play-linear",
  },
  {
    id: "annotation-queue",
    label: "Add to annotation queue",
    icon: "solar:clipboard-list-linear",
  },
];

// Session-specific
import SessionGrid from "./Session-grid";
import { initialVisibility, resolveColumnVisibility } from "./common";
import { REPLAY_MODULES } from "./ReplaySessions/configurations";
import {
  useReplaySessionsStoreShallow,
  useSessionsGridStore,
  useSessionsGridStoreShallow,
} from "./ReplaySessions/store";
import { REPLAY_ACTION_ID, REPLAY_TYPES } from "./ReplaySessions/constants";
import {
  withoutReplayForRestrictedOrgs,
  withReplayLockedForViewers,
} from "./ReplaySessions/replayAccess";
import ObserveHandoff from "src/sections/simulate/environments/evidence/ObserveHandoff";
import {
  EVIDENCE_ACTION_ID,
  EVIDENCE_COPY,
} from "src/sections/simulate/environments/evidence/evidence.constants";
import { HANDOFF_COPY } from "src/sections/simulate/environments/evidence/reviewCopy";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { observeSelection } from "src/api/simulate-environments/evidenceReview";
import { useCreateReplaySessions } from "src/api/project/replay-sessions";
import { useMutation } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import ColumnConfigureDropDown from "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown";
import useProjectFilterField from "../UsersView/useProjectFilterField";
import { sanitizeColumnStateSort } from "../UsersView/userSortContract";
import CustomColumnDialog from "../LLMTracing/CustomColumnDialog";
import {
  reorderColumns,
  columnStateToOrder,
  isColumnOrderDirty,
} from "../LLMTracing/savedViewColumns";
import { dateFilterEqual, filtersContentEqual } from "../saved-view-utils";
import { resolvePresetDateFilter } from "../timeWindowPresets";
import {
  DEFAULT_OBSERVE_LIST_DATE_OPTION,
  getDefaultObserveListDateRangeForMode,
} from "../dateRangeDefaults";
import { useCursorAttributeInventory } from "../LLMTracing/useCursorAttributeInventory";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useRestrictSimulateToEnvironments } from "src/hooks/useRestrictSimulateToEnvironments";
import { isGridApiLive, withLiveGridApi } from "src/utils/gridApi";
import {
  startObserveDateRangeTimer,
  startObserveFilterTimer,
} from "../LLMTracing/observeActionTimers";

const getLiveSessionGridApi = (gridRef) => {
  const api = gridRef?.current?.api;
  return isGridApiLive(api) ? api : null;
};

// Saved column state may sort by a column the backend no longer flags
// `sortable` in the loaded columns; drop that sort so it is never sent.
// Callers wait for the backend columns before applying.
const applySavedColumnState = (api, state, columns) => {
  const sortableIds = new Set(
    columns.filter((c) => c.sortable === true).map((c) => c.id),
  );
  api.applyColumnState({
    state: sanitizeColumnStateSort(state, (colId) => sortableIds.has(colId)),
    applyOrder: true,
  });
};

// Build filter fields dynamically from session columns + base fields
const buildSessionFilterFields = (sessionColumns) => {
  const baseIds = new Set(SESSION_FILTER_FIELDS.map((f) => f.id));
  const extra = (sessionColumns || [])
    .filter((col) => !baseIds.has(col.id) && col.name)
    .map((col) => {
      const category =
        col.groupBy === "Annotation Metrics"
          ? "annotation"
          : col.groupBy === "Evaluation Metrics"
            ? "eval"
            : "system";
      return {
        id: col.id,
        name: col.name,
        category,
        type: col.dataType === "number" ? "number" : "string",
      };
    });
  return [...SESSION_FILTER_FIELDS, ...extra];
};

// Default filter and date range
const defaultFilterBase = [
  {
    column_id: "",
    filter_config: { filter_type: "", filter_op: "", filter_value: "" },
  },
];

// Date label helper — mirrors LLMTracingView so the toolbar button reflects
// the restored URL state (shows picked dates for Custom, "Past N" for presets).
const PRESET_DATE_LABELS = {
  Today: "Today",
  Yesterday: "Yesterday",
  "7D": "Past 7D",
  "30D": "Past 30D",
  "3M": "Past 3M",
  "6M": "Past 6M",
  "12M": "Past 12M",
  "30 mins": "Past 30 mins",
  "6 hrs": "Past 6 hrs",
};

export const getDateLabel = (dateFilter) => {
  const option = dateFilter?.dateOption;
  if (option && option !== "Custom") {
    return PRESET_DATE_LABELS[option] || `Past ${option}`;
  }
  return (
    dateRangeText(dateFilter?.dateFilter) ||
    `Past ${DEFAULT_OBSERVE_LIST_DATE_OPTION}`
  );
};

/** The filters a link brings (the address is the only place they are). A link
 * that cannot be read brings none. */
const readSessionLinkFilters = () => {
  try {
    const raw = new URLSearchParams(window.location.search).get(
      OBSERVE_LINK_FILTER_PARAM,
    );
    return raw
      ? hydrateStoredFilterList(JSON.parse(raw)).map((filter, index) => ({
          ...filter,
          id: `observe-link-${index}`,
        }))
      : [];
  } catch {
    return [];
  }
};

// No-op extra properties for session filters (no reverse eval logic needed)
const noopExtraProperties = () => ({});

const SessionsView = ({ mode = "project", userIdForUserMode = null }) => {
  const restrictSimulateToEnvironments = useRestrictSimulateToEnvironments();
  const sessionBulkActions = useMemo(
    () =>
      withoutReplayForRestrictedOrgs(
        SESSION_BULK_ACTIONS,
        restrictSimulateToEnvironments,
      ),
    [restrictSimulateToEnvironments],
  );
  const isUserMode = mode === "user";
  const { currentWorkspaceId } = useWorkspace();
  const { user } = useAuthContext();
  const { observeId: routeObserveId } = useParams();
  const observeId = isUserMode ? null : routeObserveId;
  const navigate = useNavigate();
  // Opened on a topic still sorting, with no session yet: the topic bar's
  // "Sorting into <topic>…" stands in place of the chart and the grid.
  const topicPending =
    useTopicFilterPending("sessions", globalThis.location?.search) &&
    !isUserMode;
  const queryClient = useQueryClient();
  const sessionGridApiRef = useRef(null);
  const {
    setHeaderConfig,
    activeViewConfig,
    setActiveViewConfig,
    registerGetViewConfig,
  } = useObserveHeader();

  // --- Filter & date state (reuse trace filter hook) ---
  const defaultDateFilter = useMemo(
    () => getDefaultObserveListDateRangeForMode(isUserMode),
    [isUserMode],
  );
  const [sessionColumns, setSessionColumns] = useState([]);

  const { validatedFilters, setDateFilter, dateFilter } = useLLMTracingFilters(
    defaultFilterBase,
    defaultDateFilter,
    "sessionFilter",
    "sessionDateFilter",
    sessionColumns,
    noopExtraProperties,
  );

  // --- Extra filters from TraceFilterPanel (popover) ---
  // A link may bring its own, as on the Trace page: they are there from the
  // first request on, and win over the ones this browser saved.
  const [linkFilters] = useState(() =>
    isUserMode ? [] : readSessionLinkFilters(),
  );
  const [extraFilters, setExtraFiltersRaw] = useState(linkFilters);
  // Saved filters hide the chips strip until they change again, as on the
  // Trace page.
  const [filterChipsSaved, setFilterChipsSaved] = useState(false);
  const setExtraFilters = useCallback((value) => {
    setExtraFiltersRaw(value);
    setFilterChipsSaved(false);
  }, []);
  const [isFilterOpen, setIsFilterOpen] = useUrlState(
    "sessionFilterOpen",
    false,
  );
  // Anchor for the filter popover when opened via the chip-row `+` or
  // by clicking an existing chip. Null falls back to the toolbar Filter
  // button (handled by ObserveToolbar).
  const [externalFilterAnchor, setExternalFilterAnchor] = useState(null);

  const hasActiveFilter = extraFilters.length > 0;
  const toolbarProjectId = useMemo(
    () =>
      observeId ||
      (isUserMode ? singleProjectIdFromFilters(extraFilters) : null),
    [extraFilters, isUserMode, observeId],
  );

  // --- Display panel state ---
  const [showCompare, setShowCompare] = useUrlState(
    "sessionShowCompare",
    false,
  );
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

  // In user mode expose an extra "Project" filter so the user can narrow
  // the cross-project session list to a subset of projects.
  const projectFilterField = useProjectFilterField({ enabled: isUserMode });
  const sessionFilterFields = useMemo(
    () =>
      projectFilterField
        ? [...SESSION_FILTER_FIELDS, projectFilterField]
        : SESSION_FILTER_FIELDS,
    [projectFilterField],
  );
  const filterChipLabelMap = useMemo(() => {
    if (!projectFilterField?.choices?.length) return undefined;
    return {
      project_id: Object.fromEntries(
        projectFilterField.choices.map((c) => [c.value, c.label]),
      ),
    };
  }, [projectFilterField]);

  // In user mode every grid is scoped by user_id. Inject a structural
  // filter that prepends to the validated filter list (same pattern
  // used by LLMTracingView).
  const userScopeFilter = useMemo(
    () =>
      isUserMode && userIdForUserMode
        ? [
            {
              column_id: "user_id",
              filter_config: {
                filter_type: "text",
                filter_op: "equals",
                filter_value: userIdForUserMode,
              },
            },
          ]
        : [],
    [isUserMode, userIdForUserMode],
  );

  // User mode carries the grid's user scope, and the project when the
  // filters narrow it to one.
  const handleAddEvals = useCallback(() => {
    const url = buildAddEvalsDraft({
      observeId: toolbarProjectId,
      rowType: "sessions",
      mainFilters: userScopeFilter,
      extraFilters,
      dateFilter,
    });
    navigate(url);
  }, [toolbarProjectId, userScopeFilter, extraFilters, dateFilter, navigate]);

  // Base filters shared with both the grid and CompareGraphPair; graphs receive
  // extraFilters / compareExtraFilters separately and merge them once.
  const primaryBaseFilters = useMemo(
    () => [...userScopeFilter, ...validatedFilters],
    [userScopeFilter, validatedFilters],
  );

  const compareBaseFilters = useMemo(
    () => [
      ...userScopeFilter,
      ...validatedFilters.filter((filter) => !isCreatedAtFilter(filter)),
    ],
    [userScopeFilter, validatedFilters],
  );

  // Combine canonical filter arrays for consumers that take a single merged list.
  const finalFilters = useMemo(() => {
    if (!extraFilters.length) return primaryBaseFilters;
    return [...primaryBaseFilters, ...extraFilters];
  }, [primaryBaseFilters, extraFilters]);

  // --- Instant eval / Insights ---
  // Both ask about exactly the sessions the grid shows (Session-grid sends
  // toBackendFilters(finalFilters), date window included).
  // Both open with the view's date preset and filters, editable there.
  const sessionViewSeed = useMemo(
    () =>
      viewSeed({
        unit: "sessions",
        filters: toBackendFilters(finalFilters),
        dateFilter,
      }),
    [finalFilters, dateFilter],
  );
  // The Topic column (Insights › Topics), and what the project's Topics
  // counts.
  const topicColumn = useObserveTopicColumn({
    projectId: isUserMode ? null : observeId,
    list: "sessions",
  });
  const topicUnit = topicColumn.unit;
  // Evaluate → Ask a question: the Ask page, about the sessions in view,
  // with the list's topic filter when one is on.
  const openAsk = useCallback(() => {
    // Only a topic of sessions narrows the Sessions list (a project whose
    // Topics counts traces opens its topics in Trace).
    const topicFilter =
      isUserMode || topicUnit === "traces"
        ? null
        : readTopicFilter(globalThis.location?.search);
    const named = useTopicFilterMeta.getState().sessions?.name;
    navigate(
      askLink(observeId, withTopicOfList(sessionViewSeed, topicFilter, named)),
    );
  }, [observeId, sessionViewSeed, navigate, isUserMode, topicUnit]);
  const openInsights = useCallback(() => {
    navigate(insightsReportLink(observeId, sessionViewSeed));
  }, [observeId, sessionViewSeed, navigate]);

  // --- Column visibility ---
  const [updateObj, setUpdateObj] = useState(initialVisibility);
  const [autoSizeOn, setAutoSizeOn] = useState(false);

  // Snapshot of updateObj at the moment a saved view becomes active, so
  // canSaveView can compare against this snapshot for views whose stored
  // config doesn't include `display.visibleColumns` (older views saved
  // before that field was being captured).
  const viewLoadedUpdateObjRef = useRef(null);

  const { mutate: updateSessionListColumnVisibility } = useMutation({
    mutationFn: (data) =>
      axios.post(endpoints.project.updateSessionListColumnVisibility(), {
        project_id: observeId,
        visibility: data,
      }),
  });

  const onSessionVisibilityColumnChange = useCallback(
    (newUpdateObj) => {
      setUpdateObj(newUpdateObj);
      setSessionColumns((cols) =>
        cols.map((col) => ({ ...col, isVisible: newUpdateObj[col.id] })),
      );
      // Only persist project-wide default visibility when actually scoped to
      // a project (not user mode — observeId is null there, and the request
      // 400s with "Project not found") and not on a saved view tab. On a
      // saved view, the per-view config owns its own visibleColumns and gets
      // persisted via the explicit Save view button.
      // Inline URL parse rather than closing over activeViewTabId (declared
      // further down in the file) to avoid a TDZ on the deps array.
      const params = new URLSearchParams(window.location.search);
      const tabKey = isUserMode ? params.get("userTab") : params.get("tab");
      const onSavedView = tabKey?.startsWith("view-");
      if (!isUserMode && !onSavedView) {
        updateSessionListColumnVisibility(newUpdateObj);
      }
    },
    [updateSessionListColumnVisibility, isUserMode],
  );

  // --- Row height ---
  const [cellHeight, setCellHeight] = useUrlState("sessionCellHeight", "Short");

  // "Save view" only surfaces on a custom saved view when the user has
  // modified its state. On a default tab the "+" button handles save-as-new,
  // so we keep Save view out of the toolbar there.
  const canSaveView = useMemo(() => {
    if (!activeViewConfig) return false;

    const baselineExtraFilters = hydrateStoredFilterList(
      activeViewConfig.extra_filters,
    );
    const baselineDisplay = activeViewConfig.display || {};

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
    // Column visibility — prefer the saved baseline (`display.visibleColumns`),
    // fall back to the snapshot taken when the view was loaded so older views
    // that never persisted visibleColumns still detect toggles.
    const baseline =
      baselineDisplay.visibleColumns &&
      typeof baselineDisplay.visibleColumns === "object"
        ? baselineDisplay.visibleColumns
        : viewLoadedUpdateObjRef.current;
    if (baseline && updateObj && typeof updateObj === "object") {
      for (const colId of Object.keys(baseline)) {
        const cur = updateObj[colId];
        if (cur !== undefined && cur !== baseline[colId]) {
          return true;
        }
      }
    }
    // Custom cols: order is captured by columnState, so we only diff the set.
    const currentCustomIds = (sessionColumns || [])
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
    if (isColumnOrderDirty(sessionColumns, baselineDisplay.columnState)) {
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
    updateObj,
    sessionColumns,
  ]);

  // Deferred so the button doesn't flicker while filter state and the baseline
  // config settle on a view-switch.
  const canSaveViewDeferred = useDeferredValue(canSaveView);

  // dateFilter lives inside `display` because the backend serializer only
  // whitelists `display` for arbitrary sub-keys (no top-level dateFilter).
  const buildViewConfig = useCallback(() => {
    const columnState =
      getLiveSessionGridApi(sessionGridApiRef)?.getColumnState?.() ?? undefined;
    const hasVisibility = updateObj && Object.keys(updateObj).length > 0;
    // customColumns separately: AG Grid drops columnState for unknown colIds,
    // so without this list the custom cols can't be reconstructed on restore.
    const customColumns = (sessionColumns || []).filter(
      (c) => c.groupBy === "Custom Columns",
    );
    return {
      display: {
        cellHeight,
        showCompare,
        dateFilter,
        ...(hasVisibility ? { visibleColumns: updateObj } : {}),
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
    cellHeight,
    showCompare,
    dateFilter,
    extraFilters,
    compareDateFilter,
    compareExtraFilters,
    updateObj,
    sessionColumns,
  ]);

  useEffect(() => {
    registerGetViewConfig(buildViewConfig);
    return () => registerGetViewConfig(null);
  }, [registerGetViewConfig, buildViewConfig]);

  const { mutate: updateSavedView } = useUpdateSavedView(observeId);
  const { mutate: updateWorkspaceSavedView } =
    useUpdateWorkspaceSavedView(USER_DETAIL_TAB_TYPE);

  const activeViewTabId = useMemo(() => {
    const params = new URLSearchParams(window.location.search);
    const key = isUserMode ? params.get("userTab") : params.get("tab");
    return key?.startsWith("view-") ? key.slice(5) : null;
  }, [activeViewConfig, isUserMode]);

  const sessionKeys = savedViewStorageKeys(
    user?.id,
    currentWorkspaceId,
    observeId,
    isUserMode ? userIdForUserMode : null,
    "sessions",
  );
  const displayStorageKey = sessionKeys.display;
  const filtersStorageKey = isUserMode ? null : sessionKeys.filters;

  const hydratedKeyRef = useRef(null);
  // Skips the save effect's first fire after a hydrate. Without this the
  // first fire closes over pre-hydrate state and overwrites what we just
  // loaded.
  const skipNextSaveRef = useRef(false);

  const writeDisplayToStorage = useCallback(() => {
    if (!displayStorageKey) return;
    const customColumns = (sessionColumns || []).filter(
      (c) => c.groupBy === "Custom Columns",
    );
    const payload = {
      cellHeight,
      showCompare,
      ...(updateObj && Object.keys(updateObj).length > 0
        ? { visibleColumns: updateObj }
        : {}),
      ...(customColumns.length > 0 ? { customColumns } : {}),
    };
    try {
      localStorage.setItem(displayStorageKey, JSON.stringify(payload));
    } catch {
      /* quota exceeded */
    }
  }, [displayStorageKey, cellHeight, showCompare, updateObj, sessionColumns]);

  useEffect(() => {
    if (!displayStorageKey || activeViewTabId) return;
    if (hydratedKeyRef.current === displayStorageKey) return;
    hydratedKeyRef.current = displayStorageKey;
    try {
      const raw = localStorage.getItem(displayStorageKey);
      if (!raw) return;
      skipNextSaveRef.current = true;
      const saved = JSON.parse(raw);
      if (saved.cellHeight) setCellHeight(saved.cellHeight);
      if (typeof saved.showCompare === "boolean") {
        setShowCompare(saved.showCompare);
      }
      if (saved.visibleColumns && typeof saved.visibleColumns === "object") {
        setUpdateObj(saved.visibleColumns);
      }
      if (
        Array.isArray(saved.customColumns) &&
        saved.customColumns.length > 0
      ) {
        // Shallow-clone so the pending ref doesn't share identity with the
        // parsed localStorage payload.
        pendingCustomColumnsRef.current = saved.customColumns.map((c) => ({
          ...c,
        }));
      }
    } catch {
      /* ignore corrupted localStorage */
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [displayStorageKey]);

  useEffect(() => {
    if (!displayStorageKey || activeViewTabId) return;
    if (hydratedKeyRef.current !== displayStorageKey) return;
    if (skipNextSaveRef.current) {
      skipNextSaveRef.current = false;
      return;
    }
    writeDisplayToStorage();
  }, [activeViewTabId, displayStorageKey, writeDisplayToStorage]);

  const [viewConflict, setViewConflict] = useState(null);
  const { data: projectSavedViews } = useGetSavedViews(
    isUserMode ? null : observeId,
  );
  const { data: workspaceSavedViews } = useGetWorkspaceSavedViews(
    isUserMode ? USER_DETAIL_TAB_TYPE : null,
  );
  const refreshSavedViews = useRefreshSavedViews(
    isUserMode ? null : observeId,
    isUserMode ? USER_DETAIL_TAB_TYPE : undefined,
  );
  const { loadedViewRef, activeSavedView } = useLoadedSavedView(
    activeViewTabId,
    isUserMode ? workspaceSavedViews : projectSavedViews,
  );

  const handleSaveView = useCallback(() => {
    if (!activeViewTabId) return;
    const config = buildViewConfig();
    const mutate = isUserMode ? updateWorkspaceSavedView : updateSavedView;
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
    buildViewConfig,
    isUserMode,
    loadedViewRef,
    updateSavedView,
    updateWorkspaceSavedView,
    setActiveViewConfig,
  ]);

  // Drained in the api-ready effect below once sessionGridApiRef populates.
  const pendingColumnStateRef = useRef(null);
  // Canonical order, to restore default when leaving a saved view.
  const canonicalOrderRef = useRef(null);
  // Saved order; the [sessionColumns] effect re-applies it on each id-set change
  // (cols land/leave), so it survives the grid-fetch race a one-shot apply lost.
  const pendingSessionOrderRef = useRef(null);
  const appliedSessionIdSetRef = useRef(null);
  // Set once the user manually drags a column; the saved-order re-apply then
  // stops reordering, so an add/remove (id-set change) doesn't revert the drag.
  const sessionUserReorderedRef = useRef(false);
  // Set when the apply effect fires before the grid mounts (hard refresh
  // into a saved view). Drained in onGridReady, otherwise the pending
  // custom-col ref is stranded.
  const pendingRefreshRef = useRef(false);

  useEffect(() => {
    if (!activeViewConfig) {
      // Default tab — reset everything the saved view applied. URL-synced
      // state reverts via useUrlState; the rest lives in useState / AG Grid
      // and needs explicit reset.
      setExtraFilters((prev) => (prev.length === 0 ? prev : []));
      setCompareDateFilter(defaultDateFilter);
      setCompareExtraFilters((prev) => (prev.length === 0 ? prev : []));
      viewLoadedUpdateObjRef.current = null;
      setUpdateObj(initialVisibility);
      const api = getLiveSessionGridApi(sessionGridApiRef);
      if (api?.setColumnsVisible) {
        const showIds = Object.keys(initialVisibility).filter(
          (id) => initialVisibility[id],
        );
        const hideIds = Object.keys(initialVisibility).filter(
          (id) => !initialVisibility[id],
        );
        if (showIds.length) api.setColumnsVisible(showIds, true);
        if (hideIds.length) api.setColumnsVisible(hideIds, false);
      }
      if (api?.resetColumnState) api.resetColumnState();
      pendingColumnStateRef.current = null;
      pendingSessionOrderRef.current = null;
      appliedSessionIdSetRef.current = null;
      sessionUserReorderedRef.current = false;
      pendingCustomColumnsRef.current = [];
      setSessionColumns((prev) =>
        reorderColumns(
          (prev || []).filter((c) => c.groupBy !== "Custom Columns"),
          canonicalOrderRef.current,
        ),
      );
      // Re-hydrate from localStorage — the mount hydrate is keyed on
      // displayStorageKey and won't re-fire on a same-project saved-view →
      // default transition.
      try {
        const raw = displayStorageKey
          ? localStorage.getItem(displayStorageKey)
          : null;
        if (raw) {
          skipNextSaveRef.current = true;
          const saved = JSON.parse(raw);
          if (saved.cellHeight) setCellHeight(saved.cellHeight);
          if (typeof saved.showCompare === "boolean") {
            setShowCompare(saved.showCompare);
          }
          if (
            saved.visibleColumns &&
            typeof saved.visibleColumns === "object"
          ) {
            setUpdateObj(saved.visibleColumns);
          }
          if (
            Array.isArray(saved.customColumns) &&
            saved.customColumns.length > 0
          ) {
            pendingCustomColumnsRef.current = saved.customColumns.map((c) => ({
              ...c,
            }));
            getLiveSessionGridApi(sessionGridApiRef)?.refreshServerSide?.({
              purge: true,
            });
          }
        }
      } catch {
        /* ignore corrupted localStorage */
      }
      return;
    }
    const display = activeViewConfig.display || {};
    if (display.cellHeight) setCellHeight(display.cellHeight);
    setShowCompare(Boolean(display.showCompare));
    if (display.dateFilter) {
      setDateFilter(display.dateFilter);
    }
    if (activeViewConfig.compare_date_filter) {
      setCompareDateFilter(
        resolvePresetDateFilter(activeViewConfig.compare_date_filter),
      );
    } else {
      setCompareDateFilter(defaultDateFilter);
    }
    const nextCompareExtraFilters = hydrateStoredFilterList(
      activeViewConfig.compare_extra_filters,
    );
    setCompareExtraFilters((prev) =>
      filtersContentEqual(prev, nextCompareExtraFilters)
        ? prev
        : nextCompareExtraFilters,
    );
    // Push visibility into AG Grid directly when the api is available so
    // the display matches without waiting for re-render. Done before the
    // snapshot below so canSaveView's baseline matches the just-applied state.
    if (display.visibleColumns && typeof display.visibleColumns === "object") {
      const next = { ...display.visibleColumns };
      setUpdateObj(next);
      const api = getLiveSessionGridApi(sessionGridApiRef);
      if (api?.setColumnsVisible) {
        const toShow = [];
        const toHide = [];
        Object.entries(next).forEach(([colId, visible]) => {
          (visible ? toShow : toHide).push(colId);
        });
        if (toShow.length) api.setColumnsVisible(toShow, true);
        if (toHide.length) api.setColumnsVisible(toHide, false);
      }
    }
    // Snapshot visibility so canSaveView can diff later toggles; covers
    // older views that didn't persist visibleColumns.
    viewLoadedUpdateObjRef.current = display.visibleColumns
      ? { ...display.visibleColumns }
      : updateObj
        ? { ...updateObj }
        : null;
    setSessionColumns((prev) =>
      (prev || []).filter((c) => c.groupBy !== "Custom Columns"),
    );
    // Shallow-clone each col so a later mutation (visibility toggle,
    // save-as-new) doesn't write through into the saved-views cache.
    const savedCustomCols = Array.isArray(display.customColumns)
      ? display.customColumns.map((c) => ({ ...c }))
      : [];
    pendingCustomColumnsRef.current = savedCustomCols;
    // Force a re-fetch so Session-grid's merge drains the queued customs.
    // When extraFilters happen to equal current state, setExtraFilters
    // returns the same ref and the dataSource memo never recreates.
    if (savedCustomCols.length > 0) {
      const api = getLiveSessionGridApi(sessionGridApiRef);
      if (api?.refreshServerSide) {
        api.refreshServerSide({ purge: true });
      } else {
        pendingRefreshRef.current = true;
      }
    }
    if (Array.isArray(display.columnState) && display.columnState.length > 0) {
      // Arm the saved order; the [sessionColumns] effect bakes it in once cols
      // land (applyColumnState alone is clobbered by the next columnDefs rebuild).
      pendingSessionOrderRef.current = columnStateToOrder(display.columnState);
      appliedSessionIdSetRef.current = null;
      sessionUserReorderedRef.current = false;
      // Queue widths/sort when customs pending — AG Grid drops unknown colIds.
      if (savedCustomCols.length > 0) {
        pendingColumnStateRef.current = display.columnState;
      } else {
        const api = getLiveSessionGridApi(sessionGridApiRef);
        if (api?.applyColumnState && sessionColumns?.length > 0) {
          applySavedColumnState(api, display.columnState, sessionColumns);
        } else {
          pendingColumnStateRef.current = display.columnState;
        }
      }
    }
    const nextExtraFilters = hydrateStoredFilterList(
      activeViewConfig.extra_filters,
    );
    setExtraFilters((prev) => {
      // Reuse the canonical saved-view comparator so property_id participates
      // in hydration equality. Otherwise switching between same-name system
      // and custom properties keeps the stale row because column_id/config
      // happen to match.
      if (filtersContentEqual(prev, nextExtraFilters)) return prev;
      return nextExtraFilters;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeViewConfig]);

  // Save keeps the filters for this project: in the saved view when one is
  // open, else in this browser, and they come back on the next visit.
  // After the saved-view effect above, which clears them on the default tab.
  const restoredFiltersKeyRef = useRef(null);
  useEffect(() => {
    if (!filtersStorageKey || activeViewTabId) return;
    if (restoredFiltersKeyRef.current === filtersStorageKey) return;
    const switchedProject = restoredFiltersKeyRef.current !== null;
    restoredFiltersKeyRef.current = filtersStorageKey;
    if (switchedProject) {
      setCompareExtraFilters([]);
    } else if (linkFilters.length) {
      setExtraFiltersRaw(linkFilters);
      return;
    }
    try {
      const raw = localStorage.getItem(filtersStorageKey);
      const restored = hydrateStoredFilterList(
        raw ? JSON.parse(raw)?.extra_filters : [],
      );
      if (restored.length) {
        setExtraFiltersRaw(restored);
        setFilterChipsSaved(true);
      } else if (switchedProject) {
        setExtraFiltersRaw([]);
        setFilterChipsSaved(false);
      }
    } catch {
      if (switchedProject) {
        setExtraFiltersRaw([]);
        setFilterChipsSaved(false);
      }
    }
  }, [filtersStorageKey, activeViewTabId, linkFilters]);
  const saveFilters = useCallback(() => {
    if (activeViewTabId) {
      handleSaveView();
    } else {
      if (!filtersStorageKey) return;
      try {
        localStorage.setItem(
          filtersStorageKey,
          JSON.stringify({ extra_filters: extraFilters }),
        );
      } catch {
        /* quota exceeded */
      }
      enqueueSnackbar("Filters saved", { variant: "success" });
    }
    setFilterChipsSaved(true);
  }, [activeViewTabId, handleSaveView, filtersStorageKey, extraFilters]);
  const forgetSavedFilters = useCallback(() => {
    if (!filtersStorageKey) return;
    try {
      localStorage.removeItem(filtersStorageKey);
    } catch {
      /* noop */
    }
  }, [filtersStorageKey]);

  // --- Replay sessions ---
  const {
    openReplaySessionDrawer,
    setReplayType,
    setOpenReplaySessionDrawer,
    setCreatedReplay,
  } = useReplaySessionsStoreShallow((s) => ({
    openReplaySessionDrawer: s.openReplaySessionDrawer,
    setReplayType: s.setReplayType,
    setOpenReplaySessionDrawer: s.setOpenReplaySessionDrawer,
    setCreatedReplay: s.setCreatedReplay,
  }));

  const {
    totalRowCount,
    totalRowCountLowerBound,
    totalRowCountIsLowerBound,
    toggledNodes,
    selectAll,
  } = useSessionsGridStoreShallow((s) => ({
    totalRowCount: s.totalRowCount,
    totalRowCountLowerBound: s.totalRowCountLowerBound,
    totalRowCountIsLowerBound: s.totalRowCountIsLowerBound,
    toggledNodes: s.toggledNodes,
    selectAll: s.selectAll,
  }));

  const { mutate: createReplaySessions } = useCreateReplaySessions();

  const onSelectionChanged = useCallback((params) => {
    const ssState =
      typeof params.api.getServerSideSelectionState === "function"
        ? params.api.getServerSideSelectionState() || {}
        : {};
    const nodes = params.api.getSelectedNodes?.() || [];
    const idsFromNodes = nodes
      .map((n) => n.data?.session_id || n.data?.id)
      .filter(Boolean);
    // Under select-all toggledNodes are the rows left out, so an empty list
    // must stay empty rather than fall back to the loaded rows.
    let toggled = idsFromNodes;
    if (ssState.selectAll) {
      toggled = ssState.toggledNodes || [];
    } else if (
      Array.isArray(ssState.toggledNodes) &&
      ssState.toggledNodes.length > 0
    ) {
      toggled = ssState.toggledNodes;
    }
    useSessionsGridStore.setState({
      toggledNodes: toggled,
      selectAll: !!ssState.selectAll,
      totalRowCount: params.api.totalRowCount,
      totalRowCountLowerBound: params.api.totalRowCountLowerBound,
      totalRowCountIsLowerBound: params.api.totalRowCountIsLowerBound,
    });
  }, []);

  const selectedCountState = getSelectionCountState({
    selectAll,
    toggledNodes,
    totalRowCount,
    totalRowCountLowerBound,
    totalRowCountIsLowerBound,
  });
  const selectedCount = selectedCountState.count;

  const [queueAnchorEl, setQueueAnchorEl] = useState(null);
  // Opt-in for filter-mode bulk add — set when the SelectAllBanner is
  // clicked; reset on select-all clear, project change, or filter change.
  const [sessionFilterSelectionMode, setSessionFilterSelectionMode] =
    useState(false);
  // The environment test's hand-off, anchored on the bulk action.
  const [evidenceAnchor, setEvidenceAnchor] = useState(null);
  const { canEdit: canAddScenarios } = useSimulationAccess();
  const { canEdit: canEditObserve } = useObserveProjectPermissions();
  // Any selection goes, select-all included: drafting runs 20 at a time.
  const bulkActions = useMemo(() => {
    let evidenceDisabledReason = null;
    if (!observeId) evidenceDisabledReason = EVIDENCE_COPY.actionNoProject;
    else if (!canAddScenarios) evidenceDisabledReason = HANDOFF_COPY.viewer;
    const replayDisabledReason = !observeId
      ? EVIDENCE_COPY.actionNoProject
      : null;
    const queueDisabledReason =
      !observeId && selectAll ? EVIDENCE_COPY.actionNoProject : null;
    return gateObserveWriteActions(
      withReplayLockedForViewers(sessionBulkActions, canAddScenarios).map(
        (one) => {
          if (one.id === EVIDENCE_ACTION_ID) {
            return {
              ...one,
              disabled: Boolean(evidenceDisabledReason),
              disabledReason: evidenceDisabledReason,
            };
          }
          if (one.id === REPLAY_ACTION_ID) {
            const disabledReason =
              replayDisabledReason || one.disabledReason || null;
            return {
              ...one,
              disabled: Boolean(one.disabled || disabledReason),
              disabledReason,
            };
          }
          if (one.id === "annotation-queue") {
            return {
              ...one,
              disabled: Boolean(queueDisabledReason),
              disabledReason: queueDisabledReason,
            };
          }
          return one;
        },
      ),
      canEditObserve,
    );
  }, [sessionBulkActions, observeId, canAddScenarios, canEditObserve, selectAll]);
  useEffect(() => {
    if (!selectAll) setSessionFilterSelectionMode(false);
  }, [selectAll]);
  useEffect(() => {
    setSessionFilterSelectionMode(false);
  }, [observeId]);
  useEffect(() => {
    setSessionFilterSelectionMode(false);
  }, [finalFilters]);

  const handleBulkAction = useCallback(
    (action, event) => {
      if (action === EVIDENCE_ACTION_ID) {
        setEvidenceAnchor(event?.currentTarget || null);
      } else if (action === REPLAY_ACTION_ID) {
        if (!observeId) return;
        // Select-all sends the grid's filters; ids are then the rows left out.
        const replayData = {
          project_id: observeId,
          replay_type: REPLAY_MODULES.SESSIONS,
          ids: (toggledNodes || []).filter(Boolean),
          select_all: selectAll,
          ...(selectAll ? { filters: toBackendFilters(finalFilters) } : {}),
        };
        createReplaySessions(replayData, {
          onSuccess: (data) => {
            setCreatedReplay(data?.data?.result);
            setReplayType(REPLAY_TYPES.NEW_GROUP);
            setOpenReplaySessionDrawer(REPLAY_MODULES?.SESSIONS, true);
          },
          onError: (error) => {
            enqueueSnackbar(
              getSafeActionErrorMessage(error, "Failed to start replay"),
              { variant: "error" },
            );
          },
        });
      } else if (action === "annotation-queue") {
        if (!observeId && selectAll) return;
        // Choosing the queue action is an explicit request to operate on the
        // header's inverted select-all set. Switch to the server-side filter
        // contract immediately; `toggledNodes` remains the exclusion list.
        if (observeId && selectAll && !sessionFilterSelectionMode) {
          setSessionFilterSelectionMode(true);
        }
        setQueueAnchorEl(event?.currentTarget || null);
      }
    },
    [
      observeId,
      toggledNodes,
      selectAll,
      finalFilters,
      sessionFilterSelectionMode,
      createReplaySessions,
      setCreatedReplay,
      setReplayType,
      setOpenReplaySessionDrawer,
    ],
  );

  // --- Refresh ---
  const refreshSessions = useCallback(() => {
    trackEvent(Events.pObserveRefreshClicked);
    // ObserveHeader dispatches observe-refresh; SessionGrid owns cursor invalidation.
    queryClient.invalidateQueries({ queryKey: ["session-list"] });
  }, [queryClient]);

  // --- Auto-size columns ---
  const handleAutoSize = useCallback(() => {
    const gridApi = getLiveSessionGridApi(sessionGridApiRef);
    if (!gridApi) return;
    const allColumnIds = [];
    gridApi.getColumnDefs()?.forEach((column) => {
      if (column?.field) allColumnIds.push(column.field);
    });
    if (!autoSizeOn) {
      setAutoSizeOn(true);
      gridApi.autoSizeColumns(allColumnIds, false);
    } else {
      setAutoSizeOn(false);
      gridApi.sizeColumnsToFit();
    }
  }, [autoSizeOn]);

  const resetSessionFilters = useCallback(() => {
    setExtraFiltersRaw([]);
    setFilterChipsSaved(false);
    setCompareExtraFilters([]);
  }, []);

  // --- Header config ---
  useEffect(() => {
    // In user mode the page lives outside the observe shell — the parent
    // page (CrossProjectUserDetailPage) renders its own header.
    if (isUserMode) return;
    setHeaderConfig((prev) => ({
      ...prev,
      text: "Sessions",
      filterSession: finalFilters,
      refreshData: refreshSessions,
      resetFilters: resetSessionFilters,
    }));
  }, [
    isUserMode,
    finalFilters,
    refreshSessions,
    resetSessionFilters,
    setHeaderConfig,
  ]);

  // --- Grid disable when replay drawer is open ---
  const shouldDisable = useMemo(() => {
    return openReplaySessionDrawer[REPLAY_MODULES.SESSIONS];
  }, [openReplaySessionDrawer]);

  const onGridReady = useCallback(
    (params) => {
      if (!isGridApiLive(params.api)) return;
      sessionGridApiRef.current = params;
      setHeaderConfig((prev) => ({ ...prev, gridApi: params.api }));
      // Drain any saved-view columnState that arrived before the grid mounted,
      // once the backend columns (with their `sortable` flag) are loaded;
      // otherwise the [sessionColumns] effect drains it when they land.
      if (
        pendingColumnStateRef.current &&
        params.api?.applyColumnState &&
        sessionColumns.length > 0
      ) {
        applySavedColumnState(
          params.api,
          pendingColumnStateRef.current,
          sessionColumns,
        );
        pendingColumnStateRef.current = null;
      }
      // Drain a queued refresh request — fires when the saved-view apply
      // effect ran before the grid mounted (hard refresh into a saved
      // view URL). Without this drain the queued custom-col ref would
      // sit forever waiting for a fetch that never comes.
      if (pendingRefreshRef.current && params.api?.refreshServerSide) {
        params.api.refreshServerSide({ purge: true });
        pendingRefreshRef.current = false;
      }
    },
    [setHeaderConfig, sessionColumns],
  );

  // Drain pendingColumnState once sessionColumns updates (custom cols
  // landed via the Session-grid merge) and the grid api is ready. Catches
  // the case where the saved view includes both custom cols AND
  // columnState — applying state before custom cols are merged would
  // silently drop widths/order/sort for the unknown colIds.
  useEffect(() => {
    if (!pendingColumnStateRef.current || !sessionColumns?.length) return;
    const api = getLiveSessionGridApi(sessionGridApiRef);
    if (!api?.applyColumnState) return;
    applySavedColumnState(api, pendingColumnStateRef.current, sessionColumns);
    pendingColumnStateRef.current = null;
  }, [sessionColumns]);

  // Bake the saved order into sessionColumns, re-applying only on id-set change
  // (so a manual drag isn't reverted); applyColumnState alone is clobbered on rebuild.
  useEffect(() => {
    if (!pendingSessionOrderRef.current) return;
    const idSetKey = (sessionColumns || [])
      .map((c) => c?.id)
      .sort()
      .join("|");
    if (idSetKey !== appliedSessionIdSetRef.current) {
      appliedSessionIdSetRef.current = idSetKey;
      // Skip the saved-order re-apply once the user has manually reordered, so
      // an add/remove (id-set change) doesn't revert the drag.
      if (!sessionUserReorderedRef.current) {
        setSessionColumns((prev) =>
          reorderColumns(prev, pendingSessionOrderRef.current),
        );
      }
    }
  }, [sessionColumns]);

  // --- Topic column (Insights › Topics) ---
  const showTopicColumn = topicColumn.enabled;
  const setTopicColumnVisible = topicColumn.setVisible;
  // View columns lists the Topic column too; its choice is the viewer's
  // own, never sent with the project's column visibility.
  const userHiddenColumnsRef = useRef(new Set());
  useEffect(() => {
    userHiddenColumnsRef.current = new Set();
  }, [observeId, userIdForUserMode, activeViewTabId]);

  const handleSessionColumnVisibility = useCallback(
    (data) => {
      const { topic, rest } = splitTopicVisibility(data);
      for (const [colId, visible] of Object.entries(rest || {})) {
        if (visible === false) {
          userHiddenColumnsRef.current.add(colId);
        } else if (visible === true) {
          userHiddenColumnsRef.current.delete(colId);
        }
      }
      if (topic !== undefined) {
        setTopicColumnVisible(topic);
        getLiveSessionGridApi(sessionGridApiRef)?.setColumnsVisible?.(
          [TOPIC_COLUMN_ID],
          topic,
        );
      }
      onSessionVisibilityColumnChange(rest);
    },
    [onSessionVisibilityColumnChange, setTopicColumnVisible],
  );
  const setSessionColumnsWithoutTopic = useCallback(
    (next) => setSessionColumns(withoutTopicColumn(next)),
    [],
  );

  // --- Column config for display panel ---
  const displayColumns = useMemo(() => {
    const listed = sessionColumns.map((col) => ({
      ...col,
      isVisible: resolveColumnVisibility(col, updateObj),
    }));
    return showTopicColumn
      ? [...listed, topicColumnEntry(topicColumn.visible)]
      : listed;
  }, [sessionColumns, updateObj, showTopicColumn, topicColumn.visible]);

  const handleHideSessionColumn = useCallback(
    (colId) => {
      if (!colId) return;
      const next = {};
      for (const col of displayColumns) {
        next[col.id] = col.id === colId ? false : Boolean(col.isVisible);
      }
      next[colId] = false;
      handleSessionColumnVisibility(next);
    },
    [displayColumns, handleSessionColumnVisibility],
  );

  // --- Custom columns ---
  const [openCustomColumn, setOpenCustomColumn] = useState(false);
  const pendingCustomColumnsRef = useRef([]);

  const [customAttributeSearch, setCustomAttributeSearch] = useState("");
  const preservedCustomAttributeKeys = useMemo(
    () =>
      (sessionColumns || [])
        .filter((column) => column?.groupBy === "Custom Columns")
        .map((column) => column.id)
        .filter(Boolean),
    [sessionColumns],
  );
  const { attributes, inventoryControlProps } = useCursorAttributeInventory({
    projectId: observeId,
    workspaceScope: isUserMode,
    workspaceScopeKey: currentWorkspaceId,
    discoveryMode: "eval_mapping",
    search: customAttributeSearch,
    preservedKeys: preservedCustomAttributeKeys,
    enabled:
      openCustomColumn &&
      Boolean(observeId || (isUserMode && currentWorkspaceId)),
  });

  const handleAddCustomColumns = useCallback((newCols) => {
    setSessionColumns((prev) => {
      const existingIds = new Set((prev || []).map((c) => c.id));
      const deduped = newCols.filter((c) => !existingIds.has(c.id));
      return [...(prev || []), ...deduped];
    });
  }, []);

  const handleRemoveCustomColumns = useCallback((idsToRemove) => {
    const removeSet = new Set(idsToRemove || []);
    setSessionColumns((prev) =>
      (prev || []).filter(
        (c) => !(c.groupBy === "Custom Columns" && removeSet.has(c.id)),
      ),
    );
  }, []);

  // --- Column configure dropdown ---
  const [openColumnConfigure, setOpenColumnConfigure] = useState(false);
  const columnConfigureRef = useRef(null);

  return (
    <>
      <Helmet>
        <title>Observe - Sessions</title>
      </Helmet>

      {/* ObserveToolbar — portals into tab bar */}
      <ObserveToolbar
        mode="sessions"
        projectId={toolbarProjectId}
        allowWorkspaceScope={isUserMode}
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
        filterFields={sessionFilterFields}
        onApplyExtraFilters={(filters) => {
          startObserveFilterTimer("panel", filters?.length ?? 0);
          setExtraFilters(filters);
          // The panel's Clear all forgets saved filters, as on Trace.
          if (!filters?.length) forgetSavedFilters();
        }}
        onApplyCompareExtraFilters={(filters) => {
          startObserveFilterTimer("panel", filters?.length ?? 0);
          setCompareExtraFilters(filters);
        }}
        onClearCompareExtraFilters={() => setCompareExtraFilters([])}
        // Columns
        columns={displayColumns}
        onColumnVisibilityChange={(e) => {
          columnConfigureRef.current = e?.currentTarget || e?.target;
          setOpenColumnConfigure(true);
        }}
        onAutoSize={handleAutoSize}
        autoSizeAllCols={autoSizeOn}
        // Row height
        cellHeight={cellHeight}
        setCellHeight={setCellHeight}
        // Compare
        isCompareActive={showCompare}
        onCompareToggle={() => {
          const next = !showCompare;
          setShowCompare(next);
          if (!next) setFilterTarget("primary");
        }}
        compareDisabledReason={
          isUserMode
            ? "Compare graph is available on a project's sessions page."
            : undefined
        }
        // Group
        groupBy="sessions"
        hiddenGroupByOptions={isUserMode ? ["users"] : []}
        // User mode: trace/span take the user back into LLMTracingView via
        // the user-detail URL. Project mode: cross-nav into observe routes.
        onGroupByChange={(key) => {
          if (isUserMode) {
            if (key !== "none" && key !== "trace" && key !== "span") return;
            const params = new URLSearchParams({ userTab: "traces" });
            if (key === "span") params.set("selectedTab", "spans");
            carryUserDetailDateWindow(
              params,
              new URLSearchParams(window.location.search),
            );
            navigate({
              pathname: `/dashboard/users/${encodeURIComponent(
                userIdForUserMode,
              )}`,
              search: `?${params}`,
            });
            return;
          }
          switch (key) {
            case "none":
            case "trace":
              navigate(`/dashboard/observe/${observeId}/llm-tracing`);
              break;
            case "span": {
              const params = new URLSearchParams({ selectedTab: "spans" });
              navigate({
                pathname: `/dashboard/observe/${observeId}/llm-tracing`,
                search: `?${params}`,
              });
              break;
            }
            case "users":
              navigate(`/dashboard/observe/${observeId}/users`);
              break;
            default:
              break;
          }
        }}
        // Bulk actions
        selectedCount={selectedCount}
        selectedCountIsLowerBound={selectedCountState.isLowerBound}
        allMatching={sessionFilterSelectionMode}
        onClearSelection={() => {
          withLiveGridApi(getLiveSessionGridApi(sessionGridApiRef), (api) =>
            api.deselectAll?.(),
          );
          useSessionsGridStore.setState({
            toggledNodes: [],
            selectAll: false,
          });
        }}
        onBulkAction={handleBulkAction}
        bulkActions={bulkActions}
        onAddEvals={handleAddEvals}
        onAddCustomColumn={() => setOpenCustomColumn(true)}
        onInstantEval={observeId ? openAsk : undefined}
        onInsights={observeId ? openInsights : undefined}
      />

      {evidenceAnchor ? (
        // Header select-all inverts toggledNodes into the rows left out, so
        // it travels as the grid's filter, as the queue's filter mode does.
        <ObserveHandoff
          anchorEl={evidenceAnchor}
          onClose={() => setEvidenceAnchor(null)}
          projectId={observeId}
          kind="session"
          {...(selectAll || sessionFilterSelectionMode
            ? {
                selection: observeSelection(
                  "session",
                  observeId,
                  toBackendFilters(finalFilters),
                  (toggledNodes || []).filter(Boolean),
                ),
              }
            : { ids: (toggledNodes || []).filter(Boolean) })}
        />
      ) : null}
      <Suspense fallback={null}>
        <AddToQueueDialog
          anchorEl={queueAnchorEl}
          onClose={() => setQueueAnchorEl(null)}
          sourceType="trace_session"
          sourceIds={
            sessionFilterSelectionMode
              ? toggledNodes || []
              : (toggledNodes || []).filter(Boolean)
          }
          itemName="Session"
          selectionMode={sessionFilterSelectionMode ? "filter" : "manual"}
          filter={sessionFilterSelectionMode ? finalFilters : null}
          projectId={sessionFilterSelectionMode ? observeId : null}
          onSuccess={() => {
            setSessionFilterSelectionMode(false);
            withLiveGridApi(getLiveSessionGridApi(sessionGridApiRef), (api) =>
              api.deselectAll?.(),
            );
            useSessionsGridStore.setState({
              toggledNodes: [],
              selectAll: false,
            });
          }}
        />
      </Suspense>

      {/* Opened from a topic: "Topic is <name> ×", its count and the way
          back to the topic page. */}
      {!isUserMode && <TopicFilterBar list="sessions" />}

      {/* Filter chips. Inject `display_name` so chips render the column's
          human-readable label instead of the raw snake_case / UUID id. */}
      <FilterChips
        extraFilters={(filterChipsSaved ? [] : extraFilters).map((f) => ({
          ...f,
          display_name:
            f.display_name ||
            sessionFilterFields.find((c) => c.id === f.column_id)?.name,
        }))}
        fieldLabelMap={filterChipLabelMap}
        onRemoveFilter={(idx) => {
          // Chips are keyed by array index, so any removal re-mounts the
          // later chips and invalidates a chip-anchored popover ref.
          setExternalFilterAnchor(null);
          setExtraFilters((prev) => prev.filter((_, i) => i !== idx));
        }}
        onClearAll={() => {
          setExternalFilterAnchor(null);
          setExtraFilters([]);
          forgetSavedFilters();
        }}
        // A project's strip saves; the all-projects (user) view has none.
        onSave={filtersStorageKey ? saveFilters : undefined}
        onAddFilter={(anchorEl) => {
          setExternalFilterAnchor(anchorEl || null);
          setIsFilterOpen(true);
        }}
        onChipClick={(_idx, anchorEl) => {
          setExternalFilterAnchor(anchorEl || null);
          setIsFilterOpen(true);
        }}
      />

      {/* Graph — hidden in user mode (no project context) */}
      {!isUserMode && !topicPending && (
        <Box sx={{ px: 2 }}>
          <Suspense fallback={null}>
            <CompareGraphPair
              showCompare={showCompare}
              observeId={observeId}
              graphEndpoint={endpoints.project.getSessionGraphData()}
              defaultMetric="latency"
              primaryGraphLabel="Session Metrics"
              trafficLabel="sessions"
              primaryFilters={primaryBaseFilters}
              primaryExtraFilters={extraFilters}
              primaryDateFilter={dateFilter}
              onPrimaryDateFilterChange={(update) => {
                startObserveDateRangeTimer();
                setDateFilter(update);
              }}
              compareFilters={compareBaseFilters}
              compareExtraFilters={compareExtraFilters}
              compareDateFilter={compareDateFilter}
              onCompareDateFilterChange={setCompareDateFilter}
              onCompareFilterToggle={handleCompareFilterToggle}
              // Opened from a topic, the list holds its sessions: so does
              // the chart.
              topic={topicParamOf(globalThis.location?.search) ?? undefined}
            />
          </Suspense>
        </Box>
      )}

      <SelectAllBanner
        visible={Boolean(observeId) && selectAll && !sessionFilterSelectionMode}
        everyPageSelected
        visibleCount={
          getLiveSessionGridApi(sessionGridApiRef)?.getDisplayedRowCount?.() ||
          0
        }
        totalMatching={
          totalRowCountIsLowerBound
            ? totalRowCountLowerBound || 0
            : totalRowCount || 0
        }
        totalMatchingIsLowerBound={totalRowCountIsLowerBound}
        noun="session"
        onSelectAll={() => {
          if (observeId) setSessionFilterSelectionMode(true);
        }}
      />

      {/* Content */}
      {/* Kept mounted while a topic sorts (its reads fill the list in), but
          not shown: an empty header under "Sorting into…" read as a list. */}
      <Box
        display="flex"
        flexDirection="column"
        data-testid="sessions-grid-area"
        sx={{
          flex: 1,
          height: "100%",
          ...(topicPending && { visibility: "hidden" }),
        }}
      >
        <SessionGrid
          columns={sessionColumns}
          setColumns={setSessionColumns}
          onUserReorder={() => {
            sessionUserReorderedRef.current = true;
          }}
          ref={sessionGridApiRef}
          updateObj={updateObj}
          filters={finalFilters}
          projectId={observeId}
          cellHeight={cellHeight}
          onSelectionChanged={onSelectionChanged}
          className={shouldDisable ? "ag-grid-disabled" : ""}
          onGridReady={onGridReady}
          pendingCustomColumnsRef={pendingCustomColumnsRef}
          canonicalOrderRef={canonicalOrderRef}
          isOnSavedView={Boolean(activeViewConfig)}
          userIdForUserMode={userIdForUserMode}
          topicColumn={topicColumn}
          onHideColumn={handleHideSessionColumn}
          hiddenColumnsRef={userHiddenColumnsRef}
        />
      </Box>

      {/* Column configure dropdown */}
      <ColumnConfigureDropDown
        open={openColumnConfigure}
        onClose={() => setOpenColumnConfigure(false)}
        anchorEl={columnConfigureRef?.current}
        columns={displayColumns}
        onColumnVisibilityChange={handleSessionColumnVisibility}
        setColumns={setSessionColumnsWithoutTopic}
        defaultGrouping="Session Columns"
      />

      <CustomColumnDialog
        open={openCustomColumn}
        onClose={() => setOpenCustomColumn(false)}
        attributes={attributes}
        existingColumns={sessionColumns}
        onAddColumns={handleAddCustomColumns}
        onRemoveColumns={handleRemoveCustomColumns}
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

SessionsView.propTypes = {
  mode: PropTypes.oneOf(["project", "user"]),
  userIdForUserMode: PropTypes.string,
};

export default SessionsView;
