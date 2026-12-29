import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { Box, Stack, Typography, useMediaQuery, useTheme } from "@mui/material";
import React, {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import Actions from "./Actions";
import { StatusCell, TrendChartCell } from "./AlertCells";
import FilterChipsRenderer from "../../../../common/EvalsTasks/Renderers/FilterChipsRenderer";
import { formatDistanceToNow } from "date-fns";
import SvgColor from "src/components/svg-color";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import axios, { endpoints } from "src/utils/axios";
import { useDebounce } from "src/hooks/use-debounce";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useAlertStore } from "../../store/useAlertStore";
import { useAlertFilterShallow } from "../../store/useAlertFilterStore";
import {
  ALERT_LIST_MULTI_VALUE_FIELDS,
  buildFilterParams,
} from "../../store/alertFilterState";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { DataTable, DataTablePagination } from "src/components/data-table";
import ErrorState from "src/components/error-state";
import { formatNumberWithCommas } from "../../../UsersView/common";
import _ from "lodash";
import {
  EARLIER_RULE_ROW_TEXT,
  getAlertFilterValue,
  isAlertMuted,
  normalizeAlertListRow,
  usesEarlierRule,
} from "../../common";

const AlertsSheetView = lazy(
  () => import("../AlertsSheetView/AlertsSheetView"),
);

// Phone budgets for the first viewport (selection / Issues / Alert Type /
// Status), cell padding included: 50/102/110/88 in the 390 grid (at most
// 350px) and 50/78/104/88 in the 360 grid (at most 320px). The tier comes
// from the grid's own client region, not the window, so a border or a
// vertical bar never pushes Alert Type or Status out of view.
const DEFAULT_CHECKBOX_WIDTH = 50; // MUI's built-in selection column.
const PHONE_WIDE = { name: 102, type: 110, status: 88 };
const PHONE_COMPACT = { name: 78, type: 104, status: 88 };
const PHONE_MIN_NAME = 64;
const PHONE_CELL_PX = 6; // each side of the phone Issues/Alert Type/Status cells
const NAME_LINE = 16;
const TYPE_LINE = 16;
const RULE_LINE = 14;
const ROW_PAD = 12;

function phoneColumnWidths({ width, selection }) {
  if (!width) return PHONE_COMPACT;
  const available = width - selection;
  const sum = ({ name, type, status }) => name + type + status;
  if (available >= sum(PHONE_WIDE)) return PHONE_WIDE;
  if (available >= sum(PHONE_COMPACT)) return PHONE_COMPACT;
  // Narrower than 360: give way in Issues first; Alert Type stays whole.
  return {
    ...PHONE_COMPACT,
    name: Math.max(
      PHONE_MIN_NAME,
      available - PHONE_COMPACT.type - PHONE_COMPACT.status,
    ),
  };
}

// Lines a label wraps to in a cell `width` px wide. A cautious average glyph
// width (0.6em) so the fixed page row height never cuts the last line.
function wrappedLines(text, width, fontSize) {
  if (!text || width <= 0) return 1;
  const glyph = fontSize * 0.6;
  const space = glyph / 2;
  let lines = 1;
  let line = 0;
  for (const word of String(text).split(/\s+/).filter(Boolean)) {
    const w = word.length * glyph;
    if (line === 0) {
      lines += Math.ceil(w / width) - 1;
      line = w % width || width;
    } else if (line + space + w <= width) {
      line += space + w;
    } else {
      lines += Math.ceil(w / width);
      line = w % width || width;
    }
  }
  return lines;
}

// The real grid owns horizontal scrolling. Measure its client region on
// size, column or data changes, and report whether its columns overflow.
function usePhoneAlertGrid(root, enabled, visibility, loading, rowCount) {
  const [viewport, setViewport] = useState({
    width: 0,
    selection: DEFAULT_CHECKBOX_WIDTH,
    overflows: false,
  });
  useLayoutEffect(() => {
    if (!enabled) return undefined;
    const scroller = root.current?.querySelector(
      ".MuiDataGrid-virtualScroller",
    );
    if (!scroller) return undefined;
    const measure = () => {
      const width = scroller.clientWidth;
      const check = root.current?.querySelector(
        ".MuiDataGrid-columnHeaderCheckbox",
      );
      const selection =
        check?.getBoundingClientRect().width || DEFAULT_CHECKBOX_WIDTH;
      const overflows = width > 0 && scroller.scrollWidth > width + 1;
      setViewport((cur) =>
        cur.width === width &&
        cur.selection === selection &&
        cur.overflows === overflows
          ? cur
          : { width, selection, overflows },
      );
    };
    measure();
    const frame = requestAnimationFrame(measure);
    const ro =
      typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    const content = scroller.querySelector(
      ".MuiDataGrid-virtualScrollerContent",
    );
    ro?.observe(scroller);
    if (content) ro?.observe(content);
    return () => {
      cancelAnimationFrame(frame);
      ro?.disconnect();
    };
  }, [root, enabled, visibility, loading, rowCount]);
  return viewport;
}

const matchMedia = (query) =>
  globalThis.matchMedia?.(query) ?? {
    matches: false,
    addListener() {},
    removeListener() {},
  };

export default function AlertsListView() {
  const queryClient = useQueryClient();
  const theme = useTheme();
  const isPhone = useMediaQuery(theme.breakpoints.down("sm"), { matchMedia });
  const listRef = useRef(null);
  const {
    handleOpenSheetView,
    selectedProject: observeId,
    mainPage,
    searchQuery,
    setHasData,
    selectedRows,
    setTotalRows,
    setCurrentPageAlertList,
    setColumns,
    setRefreshFn,
    columns: storeColumns,
  } = useAlertStore();

  const debouncedSearchTerm = useDebounce(searchQuery, 300);
  const { activeFilters } = useAlertFilterShallow();

  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  // The store is the single selection owner, including removals from the
  // confirmation dialog. No effect may restore IDs after a scope reset.
  const rowSelection = useMemo(
    () =>
      Object.fromEntries(
        selectedRows
          .filter((row) => row?.id != null)
          .map((row) => [row.id, true]),
      ),
    [selectedRows],
  );
  // Derive column visibility from the store's columns (set by ColumnDropdown via Actions)
  const columnVisibility = useMemo(() => {
    if (!storeColumns || storeColumns.length === 0) {
      // Default: hide trends and filters
      return { trends: false, filters: false };
    }
    const vis = {};
    for (const col of storeColumns) {
      const key = _.camelCase(col.id);
      if (col.isVisible === false) {
        vis[key] = false;
      }
    }
    // Always apply defaults for initially-hidden columns
    if (!Object.prototype.hasOwnProperty.call(vis, "trends"))
      vis.trends = false;
    if (!Object.prototype.hasOwnProperty.call(vis, "filters"))
      vis.filters = false;
    return vis;
  }, [storeColumns]);

  const extractedFilterObject = useMemo(
    () => buildFilterParams(activeFilters, ALERT_LIST_MULTI_VALUE_FIELDS),
    [activeFilters],
  );

  // Narrowing the result set can leave the current page out of range, and the
  // API does not clamp — it returns an empty table with a total that says
  // otherwise. Adjusted during render rather than in an effect: an effect runs
  // after commit, so the query would fire once for the stale page before the
  // reset landed. Keyed on the serialized filters because the panel re-emits
  // an equal-but-new object when it opens, which must not move the user.
  const resultSetKey = `${JSON.stringify(extractedFilterObject)}|${debouncedSearchTerm}`;
  const [prevResultSetKey, setPrevResultSetKey] = useState(resultSetKey);
  if (resultSetKey !== prevResultSetKey) {
    setPrevResultSetKey(resultSetKey);
    setPage(0);
  }

  // Register refresh function in the store
  const refreshFn = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["alerts-list"] });
  }, [queryClient]);

  useEffect(() => {
    setRefreshFn(refreshFn);
    return () => setRefreshFn(null);
  }, [refreshFn, setRefreshFn]);

  // Fetch data
  const { data, isLoading, isError, isFetching, refetch } = useQuery({
    queryKey: [
      "alerts-list",
      page,
      pageSize,
      debouncedSearchTerm,
      extractedFilterObject,
      mainPage ? null : observeId,
      mainPage,
    ],
    queryFn: () => {
      const rawParams = {
        page_number: page,
        page_size: pageSize,
        search_text: debouncedSearchTerm || undefined,
        ...(!mainPage && observeId ? { project_id: observeId } : {}),
        ...extractedFilterObject,
      };
      return axios.get(endpoints.project.getMonitorList(), {
        params: rawParams,
        paramsSerializer: (params) => {
          const searchParams = new URLSearchParams();
          Object.entries(params).forEach(([key, value]) => {
            if (value === undefined || value === null || value === "") return;
            if (key === "project_id" && Array.isArray(value)) {
              value.forEach((v) => v && searchParams.append("project_id", v));
            } else {
              searchParams.append(key, value);
            }
          });
          return searchParams.toString();
        },
      });
    },
    select: (d) => d.data?.result,
    keepPreviousData: true,
    meta: { errorHandled: true },
    refetchInterval: (query) =>
      query.state.status === "error" ? false : 10000,
  });

  const items = useMemo(
    () => (data?.table ?? []).map(normalizeAlertListRow),
    [data],
  );
  const total = data?.metadata?.total_rows ?? 0;
  // A shrinking total (delete, status change, another user's delete seen by
  // the poll) can leave the page past the end; move back to the last page.
  // Only on a settled response, so a stale cached total cannot move the user.
  const lastPage = Math.max(0, (data?.metadata?.total_pages ?? 0) - 1);
  if (data && !isFetching && page > lastPage) {
    setPage(lastPage);
  }
  const hasEarlierRule = items.some(usesEarlierRule);
  const viewport = usePhoneAlertGrid(
    listRef,
    isPhone,
    columnVisibility,
    isLoading,
    items.length,
  );
  const phoneWidths = phoneColumnWidths(viewport);
  const nameWidth = phoneWidths.name;
  const typeWidth = phoneWidths.type;
  // DataTable uses one fixed row height for the page. On phones it fits two
  // name lines, plus a separate budget for the wrapped earlier-rule note,
  // and the most lines any current Alert Type label wraps to.
  const phoneRowHeight = useMemo(() => {
    const text = (width) => width - 2 * PHONE_CELL_PX;
    const typeLines = Math.max(
      1,
      ...items.map((row) => wrappedLines(row.metricType, text(typeWidth), 11)),
    );
    const ruleLines = hasEarlierRule
      ? wrappedLines(EARLIER_RULE_ROW_TEXT, text(nameWidth), 10)
      : 0;
    return Math.max(
      ROW_HEIGHT.twoLine,
      2 * NAME_LINE + ruleLines * RULE_LINE + ROW_PAD,
      typeLines * TYPE_LINE + ROW_PAD,
    );
  }, [items, hasEarlierRule, nameWidth, typeWidth]);
  const rowHeight = isPhone
    ? phoneRowHeight
    : hasEarlierRule
      ? ROW_HEIGHT.twoLine
      : ROW_HEIGHT.default;

  // Sync store state on data change
  useEffect(() => {
    if (data) {
      setTotalRows(total);
      setCurrentPageAlertList(items);
      setHasData(total > 0 || !!debouncedSearchTerm || !!extractedFilterObject);
      // Set column config from server
      const excludedKeys = ["created_at", "updated_at"];
      const filteredColumns = data?.column_config?.filter(
        (col) => !excludedKeys.includes(col.id),
      );
      if (filteredColumns) {
        setColumns(filteredColumns);
      }
    }
  }, [
    data,
    items,
    total,
    debouncedSearchTerm,
    extractedFilterObject,
    setTotalRows,
    setCurrentPageAlertList,
    setHasData,
    setColumns,
  ]);

  // Sync row selection → store selectedRows
  const handleRowSelectionChange = useCallback((_selection, selected) => {
    useAlertStore.setState({
      selectedRows: selected,
      selectedAll: false,
      excludingIds: new Set(),
    });
  }, []);

  const columns = useMemo(
    () => [
      {
        id: "name",
        accessorKey: "name",
        header: "Issues",
        ...(isPhone
          ? { size: nameWidth }
          : { meta: { flex: 2 }, minSize: 120 }),
        cell: ({ getValue, row, tabIndex }) => {
          const isMuted = isAlertMuted(row.original);
          const label = getValue();
          const fullName = typeof label === "string" ? label : undefined;
          const name = (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                minWidth: 0,
              }}
            >
              {/* The whole name on hover and on keyboard focus: the grid
                  moves focus onto the name through its roving tabindex. */}
              <CustomTooltip
                show={Boolean(fullName)}
                title={fullName ?? ""}
                arrow
                placement="bottom-start"
              >
                <Typography
                  variant="body2"
                  noWrap={!isPhone}
                  title={fullName}
                  aria-label={fullName}
                  tabIndex={tabIndex}
                  sx={{
                    fontWeight: 500,
                    minWidth: 0,
                    ...(isPhone && {
                      whiteSpace: "normal",
                      overflowWrap: "anywhere",
                      overflow: "hidden",
                      display: "-webkit-box",
                      WebkitBoxOrient: "vertical",
                      WebkitLineClamp: 2,
                    }),
                  }}
                  data-alert-row-name={row.original?.name}
                  data-alert-row-id={row.original?.id}
                >
                  {label}
                </Typography>
              </CustomTooltip>
              {isMuted && (
                <SvgColor
                  src="/assets/icons/ic_mute.svg"
                  sx={{
                    height: 13,
                    width: 13,
                    flexShrink: 0,
                    bgcolor: "status.danger.solid",
                  }}
                />
              )}
            </Box>
          );
          if (!usesEarlierRule(row.original)) return name;
          return (
            <Stack
              sx={{ height: "100%", minWidth: 0, justifyContent: "center" }}
            >
              {name}
              <Typography
                variant="s3"
                color="text.secondary"
                noWrap={!isPhone}
                sx={
                  isPhone
                    ? {
                        whiteSpace: "normal",
                        overflowWrap: "anywhere",
                        minWidth: 0,
                      }
                    : undefined
                }
                title={EARLIER_RULE_ROW_TEXT}
                data-alert-row-rule="earlier"
              >
                {EARLIER_RULE_ROW_TEXT}
              </Typography>
            </Stack>
          );
        },
      },
      {
        id: "status",
        accessorKey: "status",
        header: "Status",
        size: isPhone ? phoneWidths.status : 100,
        enableSorting: false,
        cell: ({ getValue }) => <StatusCell value={getValue()} />,
      },
      {
        id: "metricType",
        accessorKey: "metricType",
        header: "Alert Type",
        ...(isPhone
          ? { size: typeWidth }
          : { meta: { flex: 1 }, minSize: 130 }),
        enableSorting: false,
        cell: ({ getValue }) =>
          isPhone ? (
            <Typography
              variant="s1"
              sx={{
                whiteSpace: "normal",
                overflowWrap: "anywhere",
                minWidth: 0,
              }}
            >
              {getValue() || "-"}
            </Typography>
          ) : (
            <Typography variant="body2" noWrap sx={{ fontSize: 11 }}>
              {getValue() || "-"}
            </Typography>
          ),
      },
      {
        id: "lastTriggered",
        accessorKey: "lastTriggered",
        header: "Last Triggered",
        size: 140,
        enableSorting: false,
        cell: ({ getValue }) => {
          const val = getValue();
          if (!val || val === "-")
            return (
              <Typography variant="body2" sx={{ fontSize: 11 }}>
                -
              </Typography>
            );
          try {
            return (
              <Typography variant="body2" noWrap sx={{ fontSize: 11 }}>
                {formatDistanceToNow(new Date(val), { addSuffix: true })}
              </Typography>
            );
          } catch {
            return (
              <Typography variant="body2" sx={{ fontSize: 11 }}>
                -
              </Typography>
            );
          }
        },
      },
      {
        id: "noOfAlerts",
        accessorKey: "noOfAlerts",
        header: "No. of triggers",
        size: 100,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography variant="body2" sx={{ fontSize: 11 }}>
            {formatNumberWithCommas(getValue())}
          </Typography>
        ),
      },
      {
        id: "updatedAt",
        accessorKey: "updated_at",
        header: "Updated at",
        size: 140,
        enableSorting: false,
        cell: ({ getValue, row }) => {
          const val = getValue() || row.original.created_at;
          if (!val) return null;
          try {
            return (
              <Typography variant="body2" noWrap sx={{ fontSize: 11 }}>
                {formatDistanceToNow(new Date(val), { addSuffix: true })}
              </Typography>
            );
          } catch {
            return null;
          }
        },
      },
      {
        id: "trends",
        accessorKey: "trends",
        header: "Trend",
        meta: { flex: 1 },
        enableSorting: false,
        cell: ({ row }) => {
          const trends = row.original.trends;
          const value = trends?.map((t) => ({
            timestamp: t?.timestamp,
            value: t?.count,
          }));
          return <TrendChartCell value={value} />;
        },
      },
      {
        id: "filters",
        accessorKey: "filters",
        header: "Filters",
        meta: { flex: 1 },
        enableSorting: false,
        cell: ({ row }) => {
          const filterValues = getAlertFilterValue(row.original);
          return <FilterChipsRenderer value={filterValues} />;
        },
      },
    ],
    [isPhone, nameWidth, typeWidth, phoneWidths.status],
  );
  const orderedColumns = useMemo(() => {
    if (!isPhone) return columns;
    const [name, status, type, ...rest] = columns;
    return [name, type, status, ...rest];
  }, [columns, isPhone]);

  const handleRowClick = useCallback(
    (row) => {
      if (row?.id) {
        handleOpenSheetView(row.id);
        trackEvent(Events.alertClicked, {
          [PropertyName.id]: row.id,
        });
      }
    },
    [handleOpenSheetView],
  );

  return (
    <>
      <Box
        ref={listRef}
        sx={{
          height: "100%",
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          overflow: "hidden",
          minHeight: 0,
          // The direct Stack is the Actions toolbar. Search takes its own
          // line so that either action group has the whole width below it.
          ...(isPhone && {
            minWidth: 0,
            '& .MuiDataGrid-cell[data-field="name"], & .MuiDataGrid-cell[data-field="metricType"], & .MuiDataGrid-cell[data-field="status"]':
              { px: `${PHONE_CELL_PX}px` },
            "& .MuiDataGrid-cellCheckbox, & .MuiDataGrid-columnHeaderCheckbox":
              { px: 0 },
            "& .MuiDataGrid-cellCheckbox .MuiCheckbox-root, & .MuiDataGrid-columnHeaderCheckbox .MuiCheckbox-root":
              {
                minWidth: 44,
                minHeight: 44,
              },
            "& > .MuiStack-root": {
              flexWrap: "wrap",
              flexShrink: 0,
              rowGap: 1.5,
              "& > .MuiFormControl-root": { minWidth: 0, flexBasis: "100%" },
              "& > .MuiStack-root": {
                ml: "auto",
                maxWidth: "100%",
                flexWrap: "wrap",
              },
            },
          }),
        }}
      >
        <Actions />
        {isPhone && !isLoading && items.length > 0 && viewport.overflows && (
          <Typography
            variant="s3"
            color="text.secondary"
            sx={{ flexShrink: 0 }}
          >
            Scroll sideways for more columns.
          </Typography>
        )}

        {isError && !data ? (
          <ErrorState
            role="alert"
            title="Couldn't load alerts"
            detail="The alerts request failed. Try again in a moment."
            onRetry={() => refetch()}
            retrying={isFetching}
            sx={{ flex: 1 }}
          />
        ) : (
          <>
            <DataTable
              ariaLabel="Alerts list"
              columns={orderedColumns}
              showScrollbar={isPhone}
              headerHeight={
                isPhone
                  ? Math.max(44, TABLE_HEADER_HEIGHT.default)
                  : undefined
              }
              data={items}
              isLoading={isLoading}
              rowCount={total}
              rowSelection={rowSelection}
              selectionScope={[
                page,
                pageSize,
                searchQuery,
                debouncedSearchTerm,
                extractedFilterObject,
                observeId,
                mainPage,
              ]}
              onRowSelectionChange={handleRowSelectionChange}
              columnVisibility={columnVisibility}
              onRowClick={handleRowClick}
              getRowId={(row) => row.id}
              enableSelection
              rowHeight={rowHeight}
              emptyMessage="No alerts found"
            />

            <DataTablePagination
              page={page}
              pageSize={pageSize}
              total={total}
              onPageChange={setPage}
              onPageSizeChange={(size) => {
                setPageSize(size);
                setPage(0);
              }}
            />
          </>
        )}
      </Box>
      <Suspense>
        <AlertsSheetView />
      </Suspense>
    </>
  );
}
