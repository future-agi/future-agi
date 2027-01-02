import {
  CLASSIC_ROW_HEIGHT,
  withClassicDensity,
} from "src/theme/classic-density";
import { Alert, Box, Button, Chip, Typography, useTheme } from "@mui/material";
import { alpha } from "@mui/material/styles";
import { formatDistanceToNow, differenceInHours } from "date-fns";
import React, {
  useContext,
  useEffect,
  useRef,
  forwardRef,
  useCallback,
  useImperativeHandle,
  useMemo,
  useState,
} from "react";
import { useNavigate } from "react-router";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useDebounce } from "src/hooks/use-debounce";
import { useSdkUrls } from "src/hooks/useSdkUrls";
import PropTypes from "prop-types";
import { DataTable, DataTablePagination } from "src/components/data-table";
import EmptyState from "src/components/empty-state";
import { quickstartTracing } from "src/components/empty-state/quickstarts";
import VolumeBarChart from "./VolumeBarChart";
import TagEditor from "./TagEditor";
import { buildProjectListApiFilters } from "./common";
import { toValidDate } from "src/utils/format-time";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import {
  OBSERVE_PROJECTS_DEFAULT_VIEW,
  observeProjectsPageQuery,
} from "src/api/project/observe-project-list";

// ── Helpers ──

const LOAD_ERROR_MESSAGE = "Could not load projects";
const EMPTY_MESSAGE = "No projects found";

const SORT_FIELD_MAP = {
  name: "name",
};

function getHealthColor(lastActive, theme) {
  const parsed = toValidDate(lastActive);
  if (!parsed) return theme.palette.text.disabled;
  const hours = differenceInHours(new Date(), parsed);
  if (hours < 1) return theme.palette.success.main;
  if (hours < 24) return theme.palette.warning.main;
  return theme.palette.text.disabled;
}

function isCurrentUtcHour(value, now = new Date()) {
  const parsed = toValidDate(value);
  return (
    parsed !== null &&
    parsed.getUTCFullYear() === now.getUTCFullYear() &&
    parsed.getUTCMonth() === now.getUTCMonth() &&
    parsed.getUTCDate() === now.getUTCDate() &&
    parsed.getUTCHours() === now.getUTCHours()
  );
}

function formatLastActive(value, { hourly = false } = {}) {
  const parsed = toValidDate(value);
  if (!parsed) return null;
  if (hourly && isCurrentUtcHour(parsed)) return "Within the last hour";
  // An hourly value is the start of the hour that holds the newest trace: in
  // the hour after it, that trace can be minutes old.
  if (hourly && differenceInHours(new Date(), parsed) < 2)
    return "Within the last 2 hours";
  return formatDistanceToNow(parsed, { addSuffix: true });
}

// ── API ──

// ── Component ──

const ObserveListView = forwardRef(
  (
    {
      searchQuery = "",
      onSelectionChanged,
      setSelectedRowsData,
      filters = null,
      onFirstRunChange,
      countPending = false,
    },
    ref,
  ) => {
    const navigate = useNavigate();
    const theme = useTheme();
    const sdkUrls = useSdkUrls();
    const role = useContext(AuthContext)?.role;
    const canEditProject = role
      ? Boolean(
          RolePermission.OBSERVABILITY[PERMISSIONS.CREATE_EDIT_PROJECT][role],
        )
      : true;

    const [page, setPage] = useState(OBSERVE_PROJECTS_DEFAULT_VIEW.page);
    const [pageSize, setPageSize] = useState(
      OBSERVE_PROJECTS_DEFAULT_VIEW.pageSize,
    );
    const [sorting, setSorting] = useState([]);
    const [rowSelection, setRowSelection] = useState({});

    useImperativeHandle(ref, () => ({
      clearSelection: () => {
        setRowSelection({});
        setSelectedRowsData?.([]);
      },
    }));

    const debouncedSearch = useDebounce(searchQuery.trim(), 500);
    const activeSort = sorting[0];
    const sortBy = activeSort
      ? SORT_FIELD_MAP[activeSort.id] ?? OBSERVE_PROJECTS_DEFAULT_VIEW.sortBy
      : OBSERVE_PROJECTS_DEFAULT_VIEW.sortBy;
    const sortOrder = activeSort
      ? activeSort.desc
        ? "desc"
        : "asc"
      : OBSERVE_PROJECTS_DEFAULT_VIEW.sortOrder;

    const apiFilters = useMemo(
      () => buildProjectListApiFilters(filters),
      [filters],
    );

    const prevQueryScopeRef = useRef({ debouncedSearch, apiFilters });
    useEffect(() => {
      const prev = prevQueryScopeRef.current;
      if (
        prev.debouncedSearch !== debouncedSearch ||
        prev.apiFilters !== apiFilters
      ) {
        prevQueryScopeRef.current = { debouncedSearch, apiFilters };
        setPage(0);
      }
    }, [debouncedSearch, apiFilters]);

    const {
      data: apiData,
      isLoading,
      isFetching,
      isPlaceholderData,
      isError,
      error,
      refetch,
    } = useQuery({
      // Same builder as the page wrapper's count, so the first view is one
      // request shared by both.
      ...observeProjectsPageQuery({
        search: debouncedSearch,
        page,
        pageSize,
        sortBy,
        sortOrder,
        apiFilters,
      }),
      placeholderData: keepPreviousData,
    });

    const items = apiData?.rows || [];
    const total = apiData?.totalRows ?? 0;

    useEffect(() => {
      // Only a settled response for this query can bound the current page.
      if (!apiData || isFetching || isPlaceholderData || isError) return;
      const lastPage = Math.max(0, Math.ceil(total / pageSize) - 1);
      if (page > lastPage) {
        setPage((current) => Math.min(current, lastPage));
      }
    }, [
      apiData,
      isFetching,
      isPlaceholderData,
      isError,
      total,
      pageSize,
      page,
    ]);

    const handleRowSelectionChange = useCallback(
      (sel, selected) => {
        setRowSelection(sel);
        if (setSelectedRowsData) {
          const ids = Array.isArray(selected)
            ? selected.map((row) => row.id)
            : Object.keys(sel || {}).filter((k) => sel[k]);
          setSelectedRowsData(ids);
        }
      },
      [setSelectedRowsData],
    );

    const columns = useMemo(
      () => [
        {
          id: "name",
          accessorKey: "name",
          header: "Project",
          meta: { flex: 1 },
          minSize: 140,
          cell: ({ getValue }) => (
            <Typography
              variant="body2"
              noWrap
              sx={{ fontWeight: 500, fontSize: 12 }}
            >
              {getValue()}
            </Typography>
          ),
        },
        {
          // id matches the data field so the grid's value accessor resolves
          // (DataTable keys getValue off `id`); avoids reaching into row.original.
          id: "issues",
          accessorKey: "issues",
          header: "Alerts",
          size: 80,
          enableSorting: false,
          cell: ({ getValue }) => {
            const count = getValue() ?? 0;
            if (count === 0) {
              return (
                <Typography
                  variant="body2"
                  sx={{ fontSize: 12, color: "text.disabled" }}
                >
                  —
                </Typography>
              );
            }
            return (
              <Chip
                label={count}
                size="small"
                sx={{
                  bgcolor: (t) => alpha(t.palette.error.main, 0.1),
                  color: "error.main",
                }}
              />
            );
          },
        },
        {
          id: "volume",
          accessorKey: "last_30_days_vol",
          header: "Volume (30d)",
          size: 200,
          enableSorting: false,
          cell: ({ row }) =>
            row.original.activity_query_complete === false ? (
              <Typography variant="body2" color="text.disabled">
                Unavailable
              </Typography>
            ) : (
              <Box sx={{ width: "100%", overflow: "hidden" }}>
                <VolumeBarChart
                  dailyVolume={row.original.daily_volume || []}
                  height={22}
                />
              </Box>
            ),
        },
        {
          id: "tags",
          accessorKey: "tags",
          header: "Tags",
          size: 150,
          enableSorting: false,
          // The list row already carries the project's tags; passing them
          // stops each row from reading /tracer/project/:id/ on its own.
          // A failed list refresh keeps the last rows, so their tags may be
          // out of date: the cell says so and pauses edits.
          cell: ({ row }) => (
            <TagEditor
              projectId={row.original.id}
              projectName={row.original.name}
              tags={Array.isArray(row.original.tags) ? row.original.tags : []}
              variant="list"
              listRefreshFailed={isError}
              onRetryList={() => refetch()}
              readOnly={!canEditProject}
            />
          ),
        },
        {
          // id matches the data field so getValue() resolves; fall back to
          // updated_at only when there's no activity yet.
          id: "last_active",
          accessorKey: "last_active",
          header: "Last Active",
          size: 160,
          enableSorting: false,
          cell: ({ getValue, row }) => {
            if (row.original.activity_query_complete === false) {
              return (
                <Typography variant="body2" color="text.disabled">
                  Unavailable
                </Typography>
              );
            }
            // Validity-aware fallback: only fall back to updated_at when the
            // activity query was not confirmed complete (legacy payloads).
            const activityDate = toValidDate(getValue());
            const parsed =
              activityDate ??
              (row.original.activity_query_complete === true
                ? null
                : toValidDate(row.original?.updated_at));
            const color = getHealthColor(parsed, theme);
            if (!parsed) return null;
            return (
              <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
                <Box
                  sx={{
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    bgcolor: color,
                    flexShrink: 0,
                  }}
                />
                <Typography variant="body2" noWrap sx={{ fontSize: 12 }}>
                  {formatLastActive(parsed, {
                    hourly:
                      activityDate !== null &&
                      row.original.activity_query_exact === false,
                  })}
                </Typography>
              </Box>
            );
          },
        },
      ],
      [canEditProject, theme, isError, refetch],
    );

    /* Nothing traced yet — not a search or filter that matched nothing. */
    // While the parent's project count is still loading, an empty list stays
    // in its loading state: the count decides between this and Get started,
    // so showing "No traces yet" first would flash two empty screens.
    const holdEmpty = countPending && total === 0;
    const isFirstRun =
      !isLoading &&
      !holdEmpty &&
      !isError &&
      total === 0 &&
      !debouncedSearch &&
      !(filters?.length > 0);
    useEffect(() => {
      onFirstRunChange?.(isFirstRun);
    }, [isFirstRun, onFirstRunChange]);

    if (isFirstRun) {
      return (
        <EmptyState
          icon="solar:routing-2-linear"
          title="No traces yet"
          description="Instrument your app once and every LLM call, tool call and agent step shows up here as a trace, grouped by project."
          docsHref="https://docs.futureagi.com/docs/observe"
          quickstart={quickstartTracing("my-project", sdkUrls)}
        />
      );
    }

    return (
      <Box
        sx={{
          height: "100%",
          display: "flex",
          flexDirection: "column",
          gap: 1,
          overflow: "hidden",
          minHeight: 0,
        }}
      >
        {isError && (
          <Alert
            severity="error"
            action={
              <Button color="inherit" size="small" onClick={() => refetch()}>
                Retry
              </Button>
            }
          >
            {getRequestErrorMessage(error, LOAD_ERROR_MESSAGE)}
          </Alert>
        )}
        <DataTable
          columns={columns}
          data={items}
          isLoading={isLoading || holdEmpty}
          rowCount={total}
          sorting={sorting}
          onSortingChange={setSorting}
          rowSelection={rowSelection}
          selectionScope={[
            page,
            pageSize,
            searchQuery,
            debouncedSearch,
            apiFilters,
          ]}
          onRowSelectionChange={handleRowSelectionChange}
          onRowClick={(row) =>
            navigate(`/dashboard/observe/${row.id}/llm-tracing`)
          }
          getRowId={(row) => row.id}
          enableSelection
          rowHeight={CLASSIC_ROW_HEIGHT.default}
          emptyMessage={isError ? "" : EMPTY_MESSAGE}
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
      </Box>
    );
  },
);

ObserveListView.displayName = "ObserveListView";

ObserveListView.propTypes = {
  searchQuery: PropTypes.string,
  onFirstRunChange: PropTypes.func,
  countPending: PropTypes.bool,
  onSelectionChanged: PropTypes.func,
  setSelectedRowsData: PropTypes.func,
  filters: PropTypes.array,
};

// The projects list keeps its pre-density look (8px spacing, original sizes).
export default withClassicDensity(ObserveListView);
