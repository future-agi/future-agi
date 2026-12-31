/* eslint-disable react/prop-types */
import { Box, Button, Chip, Stack, Tooltip, useTheme } from "@mui/material";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import "src/styles/clean-data-table.css";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import useFitHeight from "src/hooks/use-fit-height";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { getRandomId, safeParse } from "src/utils/utils";
import { readQuery, endpoints } from "src/utils/axios";
import { useParams } from "src/routes/hooks";
import { useUrlState } from "src/routes/hooks/use-url-state";
import NumberQuickFilterPopover from "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover";

import {
  AllowedGroups,
  applyQuickFilters,
  SPAN_DEFAULT_COLUMNS,
  mergeCellStyle,
  generateAnnotationColumnsForTracing,
  normalizeConfigKeys,
} from "./common";
import CustomTraceRenderer from "./Renderers/CustomTraceRenderer";
import CustomTraceHeaderRenderer from "./Renderers/CustomTraceHeaderRenderer";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { statusBar } from "src/components/run-insights/traces-tab/common";
import { LazySpanDetailDrawer } from "./lazyDetailDrawers";
import { useLLMTracingStoreShallow, useSpanGridStore } from "./states";
import { userTraceRowHeightMapping } from "../UsersView/common";
import IPOPTooltipComponent from "./Renderers/IPOPTooltipComponent";
import { RENDERER_CONFIG } from "./Renderers/common";
import { NameCell } from "./Renderers";
import IPOPCell from "./Renderers/IPOPCell";
import { getLlmCellText } from "./formatters";
import { isCellValueEmpty } from "src/components/table/utils";
import {
  CONTENT_UNAVAILABLE_VALUE,
  isSideUnavailable,
} from "src/components/traceDetailDrawer/contentUnavailable";
import { APP_CONSTANTS } from "src/utils/constants";
import { useShallowToggleAnnotationsStore } from "../../agents/store";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import ErrorState from "src/components/error-state";
import NoRowsOverlay from "src/sections/project-detail/CompareDrawer/NoRowsOverlay";
import {
  failServerSideGridRead,
  getQueryReadMessage,
  getQueryReadState,
} from "src/utils/queryReadState";
import {
  createListCursorPagination,
  isListCursorContinuationLimitError,
  loadExactListPage,
  requestListWithLegacyAttributeKeysFallback,
  retryServerSideCursorLoad,
  resumePendingListPage,
  shareInFlightListPage,
} from "src/utils/listCursorPagination";
import ListCursorContinuationNotice from "./ListCursorContinuationNotice";
import { createFirstPageTelemetryReporter } from "./firstPageTelemetry";
import { getListTotalState } from "./listTotalMetadata";
import { getSpanPhysicalRowId } from "./spanPhysicalIdentity";
import {
  ATTRIBUTE_KEY_BUDGET_MESSAGE,
  getTraceAttributeRequestKey,
  isAttributeKeyBudgetError,
} from "./traceAttributeRequest";
import {
  parseAxiosResult,
  parseSpanObserveListResponse,
} from "src/api/project/observe-contracts";
import {
  getCanonicalColumnSnapshot,
  mergeColumnsWithAuthoritativeConfig,
} from "./defaultColumns";
import {
  OBSERVE_GRID_MAX_BLOCKS_IN_CACHE,
  OBSERVE_GRID_MAX_CONCURRENT_REQUESTS,
} from "src/config/runtime_limits";
import {
  boundObserveListRow,
  compactObserveListResponse,
} from "./observeListPayload";
import { isExpectedRequestCancellation } from "src/utils/cacheUtils";
import Iconify from "src/components/iconify";
import useObserveListScope from "./useObserveListScope";
import SkillFilterPausedState from "./SkillFilterPausedState";
import { scoredLabelId, withScoredColumnsInView } from "./scoreFilter";
import { RAN_AFTER_LOADING_COLUMN_ID } from "./defaultColumns";
import {
  OBSERVE_SKILL_COPY,
  SKILL_LOAD_SPAN,
  ranAfterLoading,
  ranAfterLoadingChip,
} from "./skillFilters";
import { isGridApiLive, withLiveGridApi } from "src/utils/gridApi";
import CursorGridPagination from "./CursorGridPagination";
import useCursorGridPagination from "./useCursorGridPagination";
import { useListGridRefresh } from "./listGridRefresh";
import useImmediateGridQueryTransition from "./useImmediateGridQueryTransition";
import { endObserveListTimers } from "./observeActionTimers";
import useSourceConfirmationHold from "./sourceConfirmationHold";
import {
  dispatchObservePageChanged,
  OBSERVE_LIST_REFRESH_EVENT,
} from "../observeEvents";
import { createListAutoRefreshBackoff } from "./listAutoRefreshBackoff";

const loadSpanObservePage = (params, signal) =>
  requestListWithLegacyAttributeKeysFallback({
    request: (nextParams) =>
      readQuery(endpoints.project.getSpansForObserveProject(), {
        params: nextParams,
        signal,
      }),
    params,
  }).then((response) =>
    parseAxiosResult(response, parseSpanObserveListResponse),
  );

// Skill traces in the span list (SKILL-TRACES §7.1, lane ST9). "Ran after
// loading" reads the span's own `fi.skills.refs` list through the normal
// attribute column hydration, with no extra request.
export const RanAfterLoadingCell = ({ value }) => {
  let refs = value;
  if (typeof refs === "string") {
    refs = safeParse(refs);
  }
  const { refs: parsed } = ranAfterLoading({
    span_attributes: { "fi.skills.refs": Array.isArray(refs) ? refs : [] },
  });
  if (!parsed.length) return null;
  const visible = parsed.slice(0, 3);
  return (
    <Stack
      direction="row"
      spacing={0.5}
      alignItems="center"
      sx={{ height: "100%", px: 1, overflow: "hidden" }}
    >
      {visible.map((ref) => (
        <Chip
          key={ref.ref}
          size="small"
          label={ranAfterLoadingChip(ref)}
          sx={{ bgcolor: "background.neutral" }}
        />
      ))}
      {parsed.length > visible.length && (
        <Box component="span" sx={{ typography: "caption", color: "text.secondary" }}>
          {OBSERVE_SKILL_COPY.moreChips(parsed.length - visible.length)}
        </Box>
      )}
    </Stack>
  );
};

RanAfterLoadingCell.propTypes = { value: PropTypes.any };

// `skill.load` rows carry a skill glyph by name (no new span type); a failed
// load is in the error tone.
export const SkillLoadNameCell = (props) => {
  const failed = props?.data?.status === "ERROR";
  return (
    <Stack direction="row" alignItems="center" sx={{ height: "100%", minWidth: 0 }}>
      <Tooltip title={OBSERVE_SKILL_COPY.card.title}>
        <Box component="span" sx={{ display: "inline-flex", pl: 1.5 }}>
          <Iconify
            icon="solar:book-bookmark-linear"
            width={13}
            aria-label={OBSERVE_SKILL_COPY.card.title}
            sx={{ color: failed ? "error.main" : "text.secondary" }}
          />
        </Box>
      </Tooltip>
      <Box
        sx={{
          minWidth: 0,
          flex: 1,
          "& .MuiTypography-root": failed ? { color: "error.main" } : {},
        }}
      >
        <NameCell {...props} />
      </Box>
    </Stack>
  );
};

SkillLoadNameCell.propTypes = { data: PropTypes.object };

// `skillTraces` comes from the grid's flag hook, so a flag change rebuilds the
// column defs and their cell renderers with it.
export const getSpanListColumnDefs = (col, { skillTraces = false } = {}) => {
  const colId = col?.id;
  const isInputOutput = colId === "input" || colId === "output";
  const isCustomColumn = col?.groupBy === "Custom Columns";

  return {
    headerName: col.name,
    ...(isCustomColumn
      ? { colId: col.id, minWidth: 180, flex: 1 }
      : {
          field: col.id,
          ...(colId === "total_tokens" ? { minWidth: 240 } : {}),
        }),
    hide: !col?.isVisible,
    context: { sourceColumn: col },
    // Custom columns use valueGetter to handle dot-notation attribute keys
    ...(isCustomColumn
      ? (() => {
          return {
            valueGetter: (params) => {
              if (!params.data) return null;
              let value = params.data[colId];
              if (value === undefined && colId.includes(".")) {
                value = colId
                  .split(".")
                  .reduce((obj, key) => obj?.[key], params.data);
              }
              if (value === undefined || value === null) return null;
              if (Array.isArray(value) || typeof value === "object") {
                return JSON.stringify(value);
              }
              return String(value);
            },
          };
        })()
      : isInputOutput
        ? {
            valueGetter: (params) => {
              const value = params.data?.[colId];
              if (isCellValueEmpty(value)) {
                return null;
              }
              const llmText = getLlmCellText(colId, value);
              if (llmText) return llmText;
              if (typeof value === "object") {
                return JSON.stringify(value);
              }
              return value;
            },
          }
        : {}),
    valueFormatter: (params) => {
      const value = params.value;
      if (isCellValueEmpty(value)) {
        return "-"; // shown when no renderer is used
      }
      // For input/output columns, valueGetter already normalized the value
      // so we don't need to do anything here
      return value;
    },
    cellRendererSelector: (params) => {
      const value = params.value;
      const column = params?.colDef?.context?.sourceColumn;
      const colId = column?.id;

      // A side listed in content_unavailable holds only a preview. Route it to
      // IPOPCell even when that preview is empty, so the cell shows the
      // marker instead of the preview or "-".
      if (
        (colId === "input" || colId === "output") &&
        isSideUnavailable(params.data, colId)
      ) {
        return { component: IPOPCell };
      }

      // The tags column stays interactive even when empty so a first tag can
      // be added via its "+ Tag" affordance. Other columns render nothing when
      // empty (valueFormatter shows "-").
      if (isCellValueEmpty(value) && colId !== "tags") {
        return null;
      }

      if (skillTraces && colId === RAN_AFTER_LOADING_COLUMN_ID) {
        return { component: RanAfterLoadingCell };
      }
      if (RENDERER_CONFIG.nameColumns.includes(colId)) {
        const spanName = params?.data?.span_name ?? params?.data?.name;
        return {
          component:
            skillTraces && spanName === SKILL_LOAD_SPAN
              ? SkillLoadNameCell
              : NameCell,
        };
      }
      if (colId === "input" || colId === "output") {
        return {
          component: IPOPCell,
        };
      }
      // Use CustomTraceRenderer for non-empty values
      return { component: CustomTraceRenderer };
    },
    cellStyle: (params) => {
      const value = params.value;
      // The tags column keeps its default left alignment so an empty "+ Tag"
      // sits where the chips will, instead of jumping from center to left.
      const cellColId = params?.colDef?.context?.sourceColumn?.id;
      if (isCellValueEmpty(value) && cellColId !== "tags") {
        return {
          display: "flex",
          alignItems: "center",
          height: "100%",
          justifyContent: "center",
        };
      }
    },
    headerComponent: CustomTraceHeaderRenderer,
    // Add tooltip for input/output columns
    ...(col?.id === "input" || col?.id === "output"
      ? {
          tooltipComponent: IPOPTooltipComponent,
          tooltipValueGetter: (params) => {
            // Never hand a content_unavailable side's preview to the tooltip.
            // The non-empty value also keeps the tooltip opening when that
            // preview is empty.
            if (isSideUnavailable(params.data, colId)) {
              return CONTENT_UNAVAILABLE_VALUE;
            }
            const value = params.value;
            // Parse value according to its type - if string (JSON from valueGetter), parse to object
            // Otherwise return as is
            if (value === null || value === undefined || value === "") {
              return null;
            }
            // If value is a string, try to parse it (it might be a JSON string from valueGetter)
            if (typeof value === "string") {
              const parsed = safeParse(value);
              // If parsing succeeded and result is an object, use it; otherwise use original string
              return typeof parsed === "object" && parsed !== null
                ? parsed
                : value;
            }
            // If value is already an object, return it directly
            return value;
          },
        }
      : {}),
  };
};

const EMPTY_EXTRA_FILTERS = [];

const SpanGrid = React.forwardRef(
  (
    {
      columns,
      setColumns,
      filters,
      extraFilters,
      setFilters,
      setExtraFilters,
      setFilterOpen,
      setLoading,
      hasEvalFilter,
      cellHeight,
      metricFilters,
      pendingCustomColumnsRef,
      canonicalOrderRef,
      canonicalColumnsRef,
      // The parent's switch; the list also stays off while it is paused for a
      // skill filter (see useObserveListScope).
      enabled: parentEnabled = true,
      // False while the list runs on a remembered project source that project
      // detail has not confirmed yet: responses are held until it is.
      sourceConfirmed = true,
      compareType,
      // Only the visible grid of a primary/compare pair renders the drawer.
      hideDetailDrawer = false,
      onEditCustomColumns,
    },
    gridRef,
  ) => {
    const { showMetricsIds, reset: resetMetricIds } =
      useShallowToggleAnnotationsStore((state) => ({
        showMetricsIds: state.showMetricsIds,
        reset: state.reset,
      }));

    const theme = useTheme();
    const gridThemeParams = useMemo(
      () => ({
        columnBorder: false,
        headerColumnBorder: false,
        wrapperBorder: { width: 0 },
        wrapperBorderRadius: 0,
        rowBorder: { width: 1, color: theme.palette.border.subtle },
        headerFontSize: "12px",
        headerFontWeight: theme.typography.fontWeightMedium,
        headerBackgroundColor: "transparent",
        headerTextColor: theme.palette.text.primary,
        rowHoverColor: theme.palette.action.hover,
      }),
      [theme.palette.text.primary, theme.typography.fontWeightMedium],
    );
    const agTheme = useAgThemeWith(gridThemeParams);
    const { observeId } = useParams();
    const [, setEvalFocus, removeEvalFocus] = useUrlState("evalFocus", false);
    const {
      spanDetailDrawerOpen,
      setSpanDetailDrawerOpen,
      setVisibleSpanTraces,
    } = useLLMTracingStoreShallow((state) => ({
      spanDetailDrawerOpen: state.spanDetailDrawerOpen,
      setSpanDetailDrawerOpen: state.setSpanDetailDrawerOpen,
      setVisibleSpanTraces: state.setVisibleSpanTraces,
    }));
    // Mount the detail drawer the first time a span opens, then keep it
    // mounted as before so its state survives closing it.
    const [detailDrawerMounted, setDetailDrawerMounted] = useState(
      Boolean(spanDetailDrawerOpen),
    );
    if (spanDetailDrawerOpen && !detailDrawerMounted) {
      setDetailDrawerMounted(true);
    }
    const [openQuickFilter, setOpenQuickFilter] = useState(null);
    const [selectedAll, setSelectedAll] = useState(false);
    const [readState, setReadState] = useState("complete");
    const readStateRef = useRef("complete");
    const readMessage = getQueryReadMessage(readState);
    const [readErrorIsBudget, setReadErrorIsBudget] = useState(false);
    const [continuationNotice, setContinuationNotice] = useState(null);
    const listScope = useObserveListScope({
      filters,
      extraFilters,
      metricFilters,
      hasEvalFilter,
    });
    const { skillTracesEnabled } = listScope;
    const enabled = parentEnabled && !listScope.blocked;
    const [gridLoading, setGridLoading] = useState(enabled);
    const firstPageRequestRef = useRef(0);
    const datasourceBuildCountRef = useRef(0);
    const firstPageTelemetryRef = useRef(null);
    if (!firstPageTelemetryRef.current) {
      firstPageTelemetryRef.current = createFirstPageTelemetryReporter(trackEvent);
    }
    const loadingRequestRef = useRef(0);
    const preserveRowsDuringNextRefreshRef = useRef(false);
    const gridElementRef = useRef(null);
    /* Fill to the bottom of the window from wherever the grid starts. */
    const fitHeight = useFitHeight(gridElementRef);
    const {
      beginPageLoad,
      endUnknown,
      frontierPage,
      hasMore,
      page,
      pageSize,
      provenNext,
      changePageSize,
      finishPageLoad,
      goToPage,
      isPageLoading,
      publishPage,
      resetPagination,
    } = useCursorGridPagination(gridRef, gridElementRef);

    // Use ref to track latest columns for comparison without triggering dataSource recreation
    const columnsRef = useRef(columns);
    const authoritativeConfigProjectRef = useRef(null);
    useEffect(() => {
      columnsRef.current = columns;
    }, [columns]);
    const requestedAttributeKeysKey = useMemo(
      () => getTraceAttributeRequestKey(columns),
      [columns],
    );

    const inFlightPageLoads = useRef(new Map());
    const cursorPagination = useRef(createListCursorPagination());
    // Consecutive 503s from the list read slow the automatic refresh down;
    // a manual reload or a successful read restores the normal cadence.
    const autoRefreshBackoff = useRef(createListAutoRefreshBackoff());
    // Read through refs only: confirming the source must not rebuild the
    // datasource, which would send the list request again.
    const { waitForSourceConfirmation, releaseHeldRequests, hasHeldRequests } =
      useSourceConfirmationHold(sourceConfirmed);
    // Gate the boundary on whether its cursor is still remembered — reset(),
    // an LRU eviction, or a filter/date/page-size change can all make a page
    // that was genuinely visited unreachable again. `frontierPage` is
    // 1-indexed (matches the UI); `canReachPage` takes the same 0-indexed
    // convention as `requestParams`.
    const furthestPage = cursorPagination.current.canReachPage(frontierPage - 1)
      ? frontierPage
      : 0;

    const refreshGrid = useCallback(
      (purge = true) => {
        inFlightPageLoads.current.clear();
        cursorPagination.current.reset();
        resetPagination();
        preserveRowsDuringNextRefreshRef.current = !purge;
        if (purge) setGridLoading(enabled);
        withLiveGridApi(gridRef?.current?.api, (api) =>
          api.refreshServerSide({ purge }),
        );
      },
      [enabled, gridRef, resetPagination],
    );
    useListGridRefresh(gridRef, refreshGrid, page);
    const continueCursorSearch = useCallback(() => {
      if (!continuationNotice) return;
      // A deliberate retry, like a manual reload, starts the cadence over.
      autoRefreshBackoff.current.reset();
      if (retryServerSideCursorLoad(gridRef?.current?.api)) {
        setContinuationNotice(null);
      }
    }, [continuationNotice, gridRef]);
    const selectionQueryKey = useMemo(
      () =>
        JSON.stringify({
          filters,
          extraFilters: extraFilters || EMPTY_EXTRA_FILTERS,
          metricFilters: metricFilters || [],
          hasEvalFilter,
          observeId,
          enabled,
          compareType,
        }),
      [
        filters,
        extraFilters,
        metricFilters,
        hasEvalFilter,
        observeId,
        enabled,
        compareType,
      ],
    );
    const filterRequestKey = useMemo(
      () =>
        JSON.stringify({
          selectionQueryKey,
          requestedAttributeKeys: requestedAttributeKeysKey,
          pageSize,
        }),
      [pageSize, selectionQueryKey, requestedAttributeKeysKey],
    );
    // A different query (filters, project, tab enabled state, compare side or
    // page size) starts with no backoff: an earlier run of 503s belonged to
    // the query it replaced.
    useEffect(() => {
      autoRefreshBackoff.current.reset();
    }, [filterRequestKey]);
    const { handoffToFirstPageRequest, transitionLoading } =
      useImmediateGridQueryTransition({
        enabled,
        filterRequestKey,
        gridRef,
        resetPagination,
      });
    const clearSelection = useCallback(() => {
      const api = gridRef?.current?.api;
      withLiveGridApi(api, (liveApi) => {
        liveApi.deselectAll?.();
        liveApi.setServerSideSelectionState?.({
          selectAll: false,
          toggledNodes: [],
        });
      });
      setSelectedAll(false);
      useSpanGridStore.setState({
        selectAll: false,
        toggledNodes: [],
      });
    }, [gridRef]);
    const previousSelectionQueryKeyRef = useRef(selectionQueryKey);
    useEffect(() => {
      if (previousSelectionQueryKeyRef.current !== selectionQueryKey) {
        clearSelection();
      }
      previousSelectionQueryKeyRef.current = selectionQueryKey;
    }, [clearSelection, selectionQueryKey]);
    // Keep the last exact same-query rows during a manual refresh. A query-key
    // change replaces the datasource and shows a neutral loading state.
    useEffect(() => {
      // A manual reload is never delayed by the backoff, and clears it.
      const manualRefresh = () => {
        autoRefreshBackoff.current.reset();
        refreshGrid(false);
      };
      const autoRefresh = (event) => {
        if (!enabled || event?.detail?.passive) return;
        if (page > 1) {
          dispatchObservePageChanged(page);
          return;
        }
        // A held read has already left the in-flight map; it is still active.
        if (inFlightPageLoads.current.size > 0 || hasHeldRequests()) return;
        // The list keeps answering 503: let this tick pass.
        if (autoRefreshBackoff.current.shouldSkipAutoRefresh()) return;
        refreshGrid(false);
      };
      // A manual "Reload rows" reloads on any page; the timer defers.
      const listRefresh = (event) =>
        event?.detail?.manual ? manualRefresh() : autoRefresh(event);
      window.addEventListener("observe-refresh", manualRefresh);
      window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);
      return () => {
        window.removeEventListener("observe-refresh", manualRefresh);
        window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);
      };
    }, [enabled, hasHeldRequests, page, refreshGrid]);

    // Keep the explicit reset event aligned with query-bound invalidation: both
    // paths clear AG Grid, the mirrored store, and the local header state.
    useEffect(() => {
      window.addEventListener("observe-reset-selection", clearSelection);
      return () =>
        window.removeEventListener("observe-reset-selection", clearSelection);
    }, [clearSelection]);

    // Grid Options
    const defaultColDef = useMemo(
      () => ({
        filter: false,
        resizable: true,
        suppressHeaderMenuButton: true,
        suppressHeaderFilterButton: true,
        suppressHeaderContextMenu: true,
        sortable: false,
        minWidth: 200,
        flex: 1,
        cellStyle: {
          padding: 0,
          height: "100%",
          display: "flex",
          flex: 1,
          flexDirection: "column",
        },
        cellRendererParams: {
          applyQuickFilters: applyQuickFilters(
            setExtraFilters,
            setOpenQuickFilter,
            setFilterOpen,
          ),
        },
      }),
      [setFilterOpen, setExtraFilters],
    );

    const { role } = useAuthContext();
    // Viewers can browse spans but not edit tags — gate the cell affordance.
    const canEditTags = Boolean(
      RolePermission.OBSERVABILITY[PERMISSIONS.CREATE_EDIT_PROJECT]?.[role],
    );
    // Tells cell renderers (e.g. TagsCell) they are on the span grid (so tag
    // edits target the span) and whether the role may edit.
    const gridContext = useMemo(
      () => ({ entityType: "span", canEditTags }),
      [canEditTags],
    );

    const scoredId = scoredLabelId(extraFilters);
    const { columnDefs } = useMemo(() => {
      // If no columns yet → return initial columnDefs
      if (!columns || columns.length === 0) {
        return {
          columnDefs: SPAN_DEFAULT_COLUMNS,
          bottomRow: [],
        };
      }

      // If columns are populated → process normally
      const grouping = {};
      const bottomRowObj = {};
      const columnDefOptions = { skillTraces: skillTracesEnabled };
      // "Ran after loading" is a skill-traces column. While they are off it is
      // left out of the grid only; the saved column list still has it.
      const shownColumns = skillTracesEnabled
        ? columns
        : columns.filter((col) => col?.id !== RAN_AFTER_LOADING_COLUMN_ID);

      for (const eachCol of shownColumns) {
        // Bucket each custom col alone so it stays flat in its store position
        // (a shared bucket collapsed them together and oscillated the order).
        if (eachCol?.groupBy && eachCol.groupBy !== "Custom Columns") {
          if (!grouping[eachCol?.groupBy]) {
            grouping[eachCol?.groupBy] = [eachCol];
          } else {
            grouping[eachCol?.groupBy].push(eachCol);
          }
        } else {
          grouping[getRandomId()] = [eachCol];
        }
      }
      const annotationColumns = generateAnnotationColumnsForTracing(
        grouping["Annotation Metrics"] || [],
        showMetricsIds,
        // A row of this list holds one value of a score, not one per person.
        { perAnnotator: false },
      );
      delete grouping["Annotation Metrics"];
      const columnDefsResult = Object.entries(grouping).flatMap(
        ([group, cols]) => {
          if (!AllowedGroups.includes(group) && cols.length === 1) {
            const c = cols[0];
            bottomRowObj[c?.id] = c?.average ? `${c?.average}` : null;
            const colDef = getSpanListColumnDefs(c, columnDefOptions);
            // Custom col: flat, but keep its width/style.
            if (c?.groupBy === "Custom Columns") {
              return {
                ...colDef,
                minWidth: 200,
                flex: 1,
                cellStyle: mergeCellStyle(colDef, { paddingInline: 0 }),
              };
            }
            return colDef;
          }
          // marryChildren + groupId keep the group movable across rebuilds.
          return {
            headerName: group,
            groupId: group,
            marryChildren: true,
            children: cols.map((c) => {
              bottomRowObj[c?.id] = c?.average ? `Average ${c?.average}` : null;
              const colDef = getSpanListColumnDefs(c, columnDefOptions);
              return {
                ...colDef,
                minWidth: 200,
                flex: 1,
                cellStyle: mergeCellStyle(colDef, { paddingInline: 0 }),
              };
            }),
          };
        },
      );
      if (annotationColumns?.length > 0) {
        for (const group of annotationColumns) {
          if (group.children) {
            columnDefsResult.push(...group.children);
          } else {
            columnDefsResult.push(group);
          }
        }
      }
      return {
        columnDefs: withScoredColumnsInView(columnDefsResult, scoredId),
        bottomRow: [
          {
            ...bottomRowObj,
          },
        ],
      };
    }, [columns, showMetricsIds, skillTracesEnabled, scoredId]);

    const dataSource = useMemo(
      () => {
        const datasourceRestarts = Math.max(
          0,
          datasourceBuildCountRef.current++,
        );
        inFlightPageLoads.current.clear();
        cursorPagination.current.reset();
        // Reads held for the previous datasource are stale: drop them.
        releaseHeldRequests();
        return {
          getRows: async (params) => {
            if (!enabled) {
              // Disabled/unresolved is not an exact empty response. Reporting
              // success here makes AG Grid publish "No spans" without ever
              // calling the list API.
              withLiveGridApi(params.api, () => params.fail?.());
              return;
            }
            let requestCompleted = false;
            const finishRequest = (result) => {
              if (requestCompleted) return;
              requestCompleted = true;
              if (result) params.success(result);
              else params.fail();
            };
            let pageNumber = 0;
            let loadingRequestId = null;
            let firstPageRequestId = null;
            let pageLoadRequestId = null;
            let pageLoadSucceeded = false;
            let pageLoadRowCount = 0;
            let requestGeneration = null;
            let requestPageSize = pageSize;
            let firstPageStartedAt = null;
            let waitedForProjectDetail = false;
            let continuationPending = false;
            try {
              if (!isGridApiLive(params.api)) return;
              loadingRequestId = ++loadingRequestRef.current;
              setLoading(true);
              const { request } = params;
              requestGeneration = cursorPagination.current.generation();

              requestPageSize = request.endRow - request.startRow;
              pageNumber = Math.floor(request.startRow / requestPageSize);
              pageLoadRequestId = beginPageLoad(pageNumber);
              if (pageNumber === 0) {
                firstPageStartedAt = Date.now();
                handoffToFirstPageRequest(filterRequestKey);
                firstPageRequestId = ++firstPageRequestRef.current;
                const preserveExistingRows =
                  preserveRowsDuringNextRefreshRef.current;
                preserveRowsDuringNextRefreshRef.current = false;
                if (!preserveExistingRows) setGridLoading(true);
                readStateRef.current = "complete";
                setReadState("complete");
                setReadErrorIsBudget(false);
                setContinuationNotice(null);
              }

              const buildParams = (page) =>
                cursorPagination.current.requestParams(page, {
                  // Omit project_id when null — backend treats absent
                  // project_id as org-scoped (used by user-detail page).
                  ...(observeId ? { project_id: observeId } : {}),
                  page_size: requestPageSize,
                  // Always sent, "[]" included: a row then carries only the
                  // attributes of visible custom columns, not every attribute.
                  attribute_keys: requestedAttributeKeysKey,
                  // Throws a cancellation, before any request, when the list
                  // has a skill filter and skill traces turned off since this
                  // datasource was built.
                  ...listScope.requestParams(),
                });

              const exactPage = await shareInFlightListPage({
                inFlight: inFlightPageLoads.current,
                key: `${requestGeneration}:${pageNumber}`,
                load: () =>
                  loadExactListPage({
                    pagination: cursorPagination.current,
                    pageNumber,
                    targetRowCount: requestPageSize,
                    loadResponse: (signal) =>
                      loadSpanObservePage(buildParams(pageNumber), signal),
                    rowsFromResponse: (response) =>
                      response.data.table.map(boundObserveListRow),
                    metadataFromResponse: (response) => response.data.metadata,
                    compactResponse: compactObserveListResponse,
                    rowIdentity: getSpanPhysicalRowId,
                    isCurrent: () =>
                      cursorPagination.current.isCurrent(requestGeneration),
                    nextResponse: (_cursor, signal) =>
                      loadSpanObservePage(buildParams(pageNumber), signal),
                  }),
              });
              // A read started from a remembered source changes nothing
              // (rows, columns, stores) until project detail confirms that
              // source. A released hold drops the response.
              const sourceHold = waitForSourceConfirmation();
              waitedForProjectDetail = Boolean(sourceHold);
              if (sourceHold && !(await sourceHold)) return;
              if (!isGridApiLive(params.api)) return;
              if (!cursorPagination.current.isCurrent(requestGeneration)) {
                // A newer filter/range owns the grid now. Do not let this stale
                // response replace its loading state with an empty overlay.
                finishRequest();
                return;
              }

              const results = exactPage.response;
              const res = results.data;
              const rows = exactPage.rows;
              const metadata = exactPage.metadata;
              if (
                resumePendingListPage({
                  page: exactPage,
                  resume: () => {
                    finishRequest();
                    if (
                      cursorPagination.current.isCurrent(requestGeneration) &&
                      isGridApiLive(params.api)
                    ) {
                      if (params.api?.retryServerSideLoads) {
                        params.api.retryServerSideLoads();
                      } else {
                        params.api?.refreshServerSide?.({ purge: false });
                      }
                    }
                  },
                })
              ) {
                continuationPending = true;
                return;
              }
              const nextReadState = getQueryReadState(results.data);
              const visibleListReadState =
                rows.length > 0 || nextReadState === "sampled"
                  ? "complete"
                  : nextReadState;
              if (pageNumber === 0 || visibleListReadState !== "complete") {
                readStateRef.current = visibleListReadState;
                setReadState(visibleListReadState);
                setReadErrorIsBudget(false);
              }
              const newCols = normalizeConfigKeys(res?.config);

              // Use ref to get latest columns for comparison without triggering dataSource recreation
              // Compare only non-custom columns to avoid unnecessary re-renders
              if (newCols) {
                // The response config is authoritative and has not had saved-
                // view state applied. Capture it even on a cold saved-view load.
                const canonical = getCanonicalColumnSnapshot(newCols);
                if (canonicalOrderRef)
                  canonicalOrderRef.current = canonical.order;
                if (canonicalColumnsRef)
                  canonicalColumnsRef.current = canonical.columns;
                const firstAuthoritativeConfig =
                  authoritativeConfigProjectRef.current !== observeId;
                authoritativeConfigProjectRef.current = observeId;
                const currentColumns = columnsRef.current || [];
                const pending = pendingCustomColumnsRef?.current || [];
                // Diff by ID set — order isn't a schema change (TH-4996).
                const newIds = new Set(newCols.map((c) => c.id));
                // A persisted custom may now be a first-class API field. Count
                // that id as represented so the collision alias doesn't make
                // every subsequent page look like a schema change.
                const currentIdSet = new Set(
                  currentColumns
                    .filter(
                      (column) =>
                        column.groupBy !== "Custom Columns" ||
                        newIds.has(column.id),
                    )
                    .map((column) => column.id),
                );
                const idSetChanged =
                  newIds.size !== currentIdSet.size ||
                  [...newIds].some((id) => !currentIdSet.has(id));
                const hasPending = pending.length > 0;
                if (idSetChanged || hasPending || firstAuthoritativeConfig) {
                  if (pending.length > 0 && pendingCustomColumnsRef) {
                    pendingCustomColumnsRef.current = [];
                  }
                  setColumns(
                    mergeColumnsWithAuthoritativeConfig(
                      currentColumns,
                      newCols,
                      pending,
                    ),
                  );
                }
              }

              const totalState = getListTotalState(metadata);
              params.api.totalRowCount = totalState.totalRowCount;
              params.api.totalRowCountLowerBound =
                totalState.totalRowCountLowerBound;
              params.api.totalRowCountIsLowerBound =
                totalState.totalRowCountIsLowerBound;
              useSpanGridStore.setState(totalState);

              const isLastPage = exactPage.isLastPage;
              const discoveredRowCount = publishPage({
                request,
                rows,
                isLastPage,
                metadata,
              });

              finishRequest({
                rowData: rows,
                rowCount: discoveredRowCount,
              });
              // Publish deduplicated (project, trace) rows for the span drawer's
              // Prev/Next navigation, clearing stale entries on an empty page.
              setTimeout(() => {
                if (!isGridApiLive(params.api)) return;
                const seen = new Set();
                const traces = [];
                params.api.forEachNode((node) => {
                  const traceId = node.data?.trace_id;
                  if (!traceId) return;
                  const projectId = node.data.project_id || null;
                  const key = `${projectId}:${traceId}`;
                  if (seen.has(key)) return;
                  seen.add(key);
                  traces.push({ traceId, projectId });
                });
                setVisibleSpanTraces(traces);
              }, 0);
              pageLoadSucceeded = true;
              pageLoadRowCount = rows.length;
              if (pageNumber === 0 && firstPageStartedAt !== null) {
                const elapsedMs = Date.now() - firstPageStartedAt;
                firstPageTelemetryRef.current(requestGeneration, {
                  elapsedMs,
                  firstRowsMs: rows.length > 0 ? elapsedMs : null,
                  transportCalls: exactPage.transportCalls ?? 1,
                  datasourceRestarts,
                  waitedForProjectDetail,
                  outcome: rows.length > 0 ? "rows" : "empty",
                  rowCount: rows.length,
                  pageSize: requestPageSize,
                  grid: "span",
                });
              }
              autoRefreshBackoff.current.recordSuccess();
              setContinuationNotice(null);
            } catch (error) {
              if (isExpectedRequestCancellation(error)) {
                return;
              }
              // An unconfirmed read shows no error state either.
              const sourceHold = waitForSourceConfirmation();
              if (sourceHold && !(await sourceHold)) return;
              if (!isGridApiLive(params.api)) return;
              if (
                requestGeneration !== null &&
                !cursorPagination.current.isCurrent(requestGeneration)
              ) {
                return;
              }
              if (isListCursorContinuationLimitError(error)) {
                // Preserve the exact checkpoint and current rows. A deliberate
                // refresh may continue; do not publish a false empty page or
                // surface this bounded pause as a query error.
                if (pageNumber === 0 && firstPageStartedAt !== null) {
                  firstPageTelemetryRef.current(requestGeneration, {
                    elapsedMs: Date.now() - firstPageStartedAt,
                    firstRowsMs: null,
                    transportCalls: error?.transportCalls ?? 1,
                    datasourceRestarts,
                    waitedForProjectDetail: Boolean(sourceHold),
                    outcome: "continuation_limit",
                    rowCount: 0,
                    pageSize: requestPageSize,
                    grid: "span",
                  });
                }
                setContinuationNotice(true);
                finishRequest();
                return;
              }
              if (
                cursorPagination.current.canRecoverFromContinuationError(
                  pageNumber,
                  error,
                )
              ) {
                inFlightPageLoads.current.clear();
                cursorPagination.current.disableCursor();
                finishRequest();
                params.api?.refreshServerSide?.({ purge: true });
                return;
              }
              // Only a 503 counts toward the auto-refresh backoff; any other
              // failure leaves the backoff as it is.
              autoRefreshBackoff.current.recordFailure(error);
              if (pageNumber === 0 && firstPageStartedAt !== null) {
                firstPageTelemetryRef.current(requestGeneration, {
                  elapsedMs: Date.now() - firstPageStartedAt,
                  firstRowsMs: null,
                  transportCalls: error?.transportCalls ?? 1,
                  datasourceRestarts,
                  waitedForProjectDetail: Boolean(sourceHold),
                  outcome: "error",
                  rowCount: 0,
                  pageSize: requestPageSize,
                  grid: "span",
                });
              }
              readStateRef.current = "error";
              setReadState("error");
              setReadErrorIsBudget(isAttributeKeyBudgetError(error));
              failServerSideGridRead({ ...params, fail: finishRequest });
            } finally {
              // Completion releases AG Grid's slot even for an obsolete cache.
              // A scheduled continuation owns its callback until resume runs.
              if (!continuationPending) {
                finishRequest();
                if (
                  !pageLoadSucceeded &&
                  requestGeneration !== null &&
                  !cursorPagination.current.isCurrent(requestGeneration)
                ) {
                  // A same-cache refresh (purge: false) cannot re-mark a block
                  // that is still loading, so this obsolete read's fail() just
                  // left it failed. Queue it again for the current generation.
                  retryServerSideCursorLoad(params.api);
                }
              }
              finishPageLoad(pageLoadRequestId, {
                succeeded: pageLoadSucceeded,
                rowCount: pageLoadRowCount,
              });
              if (
                !continuationPending &&
                firstPageRequestId !== null &&
                firstPageRequestId === firstPageRequestRef.current
              ) {
                // The newest started page-zero request owns the loading state.
                // Cursor generations guard row publication above, but they must
                // not keep the overlay alive when a transition invalidates this
                // request before AG Grid starts its replacement. A replacement
                // getRows call increments the id and re-enters loading.
                setGridLoading(false);
                endObserveListTimers(pageLoadSucceeded ? "ok" : "error");
              }
              if (
                !continuationPending &&
                loadingRequestId !== null &&
                loadingRequestId === loadingRequestRef.current
              ) {
                setLoading(false);
              }
            }
          },
        };
      },
      // Using columnsRef for comparison to avoid adding columns to deps
      // which would cause dataSource recreation on visibility changes
      // eslint-disable-next-line react-hooks/exhaustive-deps
      [
        // Keep an in-flight semantic request alive when the parent rebuilds
        // equivalent filter arrays. Resetting the datasource in that case
        // invalidates the cursor generation and leaves the grid loading after
        // the completed page has already published its rows/empty result.
        filterRequestKey,
        beginPageLoad,
        finishPageLoad,
        handoffToFirstPageRequest,
        publishPage,
        setLoading,
      ],
    );

    // Propagate drag-reorder to parent so the View columns dropdown stays in sync.
    const onColumnMoved = useCallback(
      (params) => {
        if (!params.finished) return;
        // User drags only; programmatic moves would feed back into setColumns.
        if (params.source !== "uiColumnMoved") return;
        const newOrder = params.api
          .getColumnState()
          .map((s) => s.colId)
          .filter((id) => id !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN);
        const byId = new Map((columns || []).map((c) => [c.id, c]));
        const reordered = newOrder.map((id) => byId.get(id)).filter(Boolean);
        const matched = new Set(newOrder);
        const unmatched = (columns || []).filter((c) => !matched.has(c.id));
        const next = [...reordered, ...unmatched];
        const changed =
          next.length !== (columns || []).length ||
          next.some((c, i) => c.id !== columns[i]?.id);
        if (changed) setColumns(next);
      },
      [columns, setColumns],
    );

    const onSelectionChanged = useCallback((params) => {
      if (!isGridApiLive(params.api)) return;
      // Trust server-side selection state verbatim — [] is valid when
      // selectAll is true (no deselections). See TraceGrid for details.
      const isServerSide =
        typeof params.api.getServerSideSelectionState === "function";
      const ssState = isServerSide
        ? params.api.getServerSideSelectionState() || {}
        : {};
      const nodes = params.api.getSelectedNodes?.() || [];
      const idsFromNodes = nodes
        .map((n) => getSpanPhysicalRowId(n.data))
        .filter(Boolean);
      const toggled = isServerSide ? ssState.toggledNodes || [] : idsFromNodes;
      useSpanGridStore.setState({
        toggledNodes: toggled,
        selectAll: !!ssState.selectAll,
      });
    }, []);

    const handleCellClick = useCallback(
      (event) => {
        if (!event?.node?.id) {
          //discard clicks on empty rows
          return;
        }
        // A regular click must not inherit a previous eval-cell focus.
        removeEvalFocus();
        if (RENDERER_CONFIG.tagColumns.includes(event?.column?.getColId())) {
          return;
        }
        if (
          event.column.getColId() === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN
        ) {
          const selected = event.node.isSelected();
          event.node.setSelected(!selected);
          // Belt-and-suspenders: sync store directly (see TraceGrid note).
          setTimeout(() => {
            if (!isGridApiLive(event.api)) return;
            const isServerSide =
              typeof event.api.getServerSideSelectionState === "function";
            const ssState = isServerSide
              ? event.api.getServerSideSelectionState() || {}
              : {};
            const nodes = event.api.getSelectedNodes?.() || [];
            const idsFromNodes = nodes
              .map((n) => getSpanPhysicalRowId(n.data))
              .filter(Boolean);
            const toggled = isServerSide
              ? ssState.toggledNodes || []
              : idsFromNodes;
            useSpanGridStore.setState({
              toggledNodes: toggled,
              selectAll: !!ssState.selectAll,
            });
          }, 0);
          return;
        }

        const traceId = event?.data?.trace_id;
        const spanId = event?.data?.span_id;
        if (!traceId || !spanId) {
          return;
        }
        // Pin detail to the span's project (see TraceGrid's row click).
        const rowProjectId = event.data.project_id;
        const sourceColumn = event.column?.getColDef?.()?.context?.sourceColumn;
        if (sourceColumn?.groupBy === "Evaluation Metrics") {
          setEvalFocus(true);
        }
        setSpanDetailDrawerOpen({
          trace_id: traceId,
          span_id: spanId,
          ...(rowProjectId ? { project_id: rowProjectId } : {}),
          filters: filters,
          fromSpansView: true,
        });

        trackEvent(Events.observeSpanidClicked);
      },
      [filters, removeEvalFocus, setEvalFocus, setSpanDetailDrawerOpen],
    );

    useEffect(() => {
      return () => resetMetricIds();
    }, [resetMetricIds]);

    // After every hook: the paused list mounts no grid, so nothing reads it.
    // Both returns are rooted at a Box holding gridElementRef, so React keeps
    // one root element across a pause and useFitHeight, which reads the ref
    // once, goes on measuring the mounted list.
    if (listScope.blocked) {
      return (
        <Box
          ref={gridElementRef}
          sx={{
            height: fitHeight ? `${fitHeight}px` : "calc(100vh - 270px)",
            display: "flex",
            flexDirection: "column",
          }}
        >
          <SkillFilterPausedState />
        </Box>
      );
    }
    return (
      <Box
        ref={gridElementRef}
        onPointerEnter={LazySpanDetailDrawer.preload}
        onFocusCapture={LazySpanDetailDrawer.preload}
        sx={{
          height: fitHeight ? `${fitHeight}px` : "calc(100vh - 270px)",
          display: "flex",
          flexDirection: "column",
        }}
      >
        {readMessage && readState !== "error" && (
          <Box
            role="status"
            sx={{
              px: 1.5,
              py: 0.75,
              fontSize: 11,
              color: "warning.main",
              bgcolor: "warning.lighter",
              borderBottom: "1px solid",
              borderColor: "warning.light",
            }}
          >
            {readMessage}
          </Box>
        )}
        <ListCursorContinuationNotice
          pending={Boolean(continuationNotice)}
          onContinue={continueCursorSearch}
        />
        {readState === "error" && (
          <ErrorState
            role="alert"
            title="Couldn't load spans"
            detail={
              readErrorIsBudget ? ATTRIBUTE_KEY_BUDGET_MESSAGE : readMessage
            }
            onRetry={readErrorIsBudget ? undefined : () => refreshGrid(true)}
            action={
              readErrorIsBudget && onEditCustomColumns ? (
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  onClick={onEditCustomColumns}
                >
                  Edit custom columns
                </Button>
              ) : undefined
            }
            sx={{ flex: 1 }}
          />
        )}
        <Box
          sx={{
            display: readState === "error" ? "none" : "flex",
            flex: 1,
            minHeight: 0,
            flexDirection: "column",
          }}
        >
        <AgGridReact
          key={`span-grid-${pageSize}`}
          style={{ flex: 1, minHeight: 0 }}
          className={`${cellHeight && cellHeight !== "Short" ? "cell-wrap " : ""}clean-data-table${continuationNotice ? " ag-grid-cursor-paused" : ""}`}
          // rowSelection={{ mode: "multiRow" }}
          rowHeight={userTraceRowHeightMapping[cellHeight]?.height ?? 40}
          theme={agTheme}
          ref={gridRef}
          columnDefs={columnDefs}
          onColumnMoved={onColumnMoved}
          defaultColDef={defaultColDef}
          context={gridContext}
          rowSelection={{ mode: "multiRow", enableClickSelection: false }}
          pagination={true}
          paginationPageSize={pageSize}
          paginationPageSizeSelector={false}
          suppressPaginationPanel={true}
          cacheBlockSize={pageSize}
          maxBlocksInCache={OBSERVE_GRID_MAX_BLOCKS_IN_CACHE}
          maxConcurrentDatasourceRequests={OBSERVE_GRID_MAX_CONCURRENT_REQUESTS}
          rowBuffer={5}
          rowModelType="serverSide"
          tooltipShowDelay={0}
          tooltipHideDelay={2000}
          tooltipInteraction={true}
          serverSideDatasource={dataSource}
          // The footer owns explicit page-transition feedback. AG Grid must be
          // free to paint the target rows before that transition can settle.
          loading={gridLoading || transitionLoading}
          suppressServerSideFullWidthLoadingRow={true}
          noRowsOverlayComponent={() =>
            continuationNotice
              ? null
              : NoRowsOverlay(
                  getQueryReadMessage(readStateRef.current) || "No spans found",
                )
          }
          onCellClicked={handleCellClick}
          onSelectionChanged={onSelectionChanged}
          // onGridReady={(params) => {
          //   timeoutRef.current = setTimeout(() => {
          //     params.api.sizeColumnsToFit([
          //       "latencyMs", "latency", "totalCost", "status", "totalCost", "cost", "totalTokens"
          //     ]);
          //   }, 200);
          // }}
          onColumnHeaderClicked={(event) => {
            if (event.column.colId !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN) {
              return;
            }
            if (!isGridApiLive(event.api)) return;

            if (selectedAll) {
              event.api.deselectAll();
              setSelectedAll(false);
            } else {
              event.api.selectAll();
              setSelectedAll(true);
            }
          }}
          // suppressColumnMoveAnimation={true}
          // suppressColumnVirtualisation={true}
          statusBar={statusBar}
          blockLoadDebounceMillis={300}
          getRowId={(d) => getSpanPhysicalRowId(d?.data)}
        />
        </Box>
        <CursorGridPagination
          disabled={
            !enabled ||
            gridLoading ||
            transitionLoading ||
            isPageLoading ||
            Boolean(continuationNotice)
          }
          loading={isPageLoading}
          page={page}
          pageSize={pageSize}
          endUnknown={endUnknown}
          furthestPage={furthestPage}
          hasMore={hasMore}
          provenNext={provenNext}
          onPageChange={goToPage}
          onPageSizeChange={changePageSize}
        />
        {!hideDetailDrawer && detailDrawerMounted && (
          <React.Suspense fallback={null}>
            <LazySpanDetailDrawer refreshGrid={refreshGrid} />
          </React.Suspense>
        )}
        <NumberQuickFilterPopover
          open={Boolean(openQuickFilter)}
          filterData={openQuickFilter}
          onClose={() => setOpenQuickFilter(null)}
          setFilters={setFilters}
        />
      </Box>
    );
  },
);

SpanGrid.displayName = "SpanGrid";

SpanGrid.propTypes = {
  columns: PropTypes.array,
  setColumns: PropTypes.func,
  filters: PropTypes.array,
  extraFilters: PropTypes.array,
  setFilters: PropTypes.func,
  setFilterOpen: PropTypes.func,
  setLoading: PropTypes.func,
  setPageMap: PropTypes.func,
  compareType: PropTypes.string,
  hideDetailDrawer: PropTypes.bool,
  onEditCustomColumns: PropTypes.func,
  hasEvalFilter: PropTypes.bool,
  cellHeight: PropTypes.string,
  metricFilters: PropTypes.array,
  enabled: PropTypes.bool,
  sourceConfirmed: PropTypes.bool,
};

export default SpanGrid;
