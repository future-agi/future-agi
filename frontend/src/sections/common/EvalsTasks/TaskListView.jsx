import {
  Box,
  Button,
  IconButton,
  Popover,
  Tooltip,
  Typography,
} from "@mui/material";
import { formatDistanceToNow } from "date-fns";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import PropTypes from "prop-types";
import _ from "lodash";
import Iconify from "src/components/iconify";
import EmptyState from "src/components/empty-state";
import RunStatusBadge from "src/components/status-badge/StatusBadge";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { DataTable, DataTablePagination } from "src/components/data-table";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { useAuthContext } from "src/auth/hooks";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import DeleteConfirmation from "./DeleteConfirmation";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";
import { readEvalTaskListPage } from "./task_list_read";
import {
  isResumableTaskStatus,
  shouldPollTaskStatus,
} from "./task_status";
import { useResumeEvalTask } from "./useResumeEvalTask";
import { extractTaskDatasetSource } from "src/sections/tasks/datasetSourceApi";
import { compactSamplingLabel } from "src/sections/tasks/components/simpleSamplingPolicy";

const POLL_INTERVAL_MS = 5000;

const VIEWER_CREATE_REASON =
  "Viewers can't create tasks. Ask a workspace admin for Member access.";
// The create endpoint needs a project in this workspace.
const NO_OBSERVE_PROJECT_REASON =
  "A task runs on an Observe project, and this workspace has none.";

// ── Status Config ──

const STATUS_CONFIG = {
  pending: { role: "neutral", icon: "solar:clock-circle-linear" },
  running: { role: "info", icon: "svg-spinners:ring-resize" },
  completed: { role: "success", icon: "solar:check-circle-linear" },
  failed: { role: "danger", icon: "solar:close-circle-linear" },
  paused: { role: "warning", icon: "solar:pause-circle-linear" },
};

const StatusBadge = ({ status }) => {
  const config = STATUS_CONFIG[status] || STATUS_CONFIG.pending;
  return (
    <RunStatusBadge
      status={status}
      label={_.capitalize(status)}
      role={config.role}
      icon={<Iconify icon={config.icon} width={13} />}
    />
  );
};

StatusBadge.propTypes = {
  status: PropTypes.string,
};

// ── Hover Popover (shared) ──

const HoverChipList = ({ items, label, emptyText }) => {
  const [anchorEl, setAnchorEl] = useState(null);
  const open = Boolean(anchorEl);
  // Short delay before closing lets the cursor cross the gap from the
  // trigger Box into the Popover Paper without dismissing it.
  const closeTimerRef = useRef(null);
  const openPopover = (e) => {
    if (closeTimerRef.current) clearTimeout(closeTimerRef.current);
    setAnchorEl(e.currentTarget);
  };
  const scheduleClose = () => {
    closeTimerRef.current = setTimeout(() => setAnchorEl(null), 120);
  };
  const cancelClose = () => {
    if (closeTimerRef.current) clearTimeout(closeTimerRef.current);
  };

  if (!items?.length) {
    return (
      <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
        <Typography variant="caption" color="text.disabled">
          {emptyText}
        </Typography>
      </Box>
    );
  }

  const firstItem =
    typeof items[0] === "string"
      ? items[0]
      : items[0].name || items[0].eval_template_name;
  const remaining = items.length - 1;

  return (
    <>
      <Box
        onMouseEnter={openPopover}
        onMouseLeave={scheduleClose}
        sx={{ display: "flex", alignItems: "center", height: "100%", gap: 0.5 }}
      >
        <Typography
          variant="caption"
          noWrap
          sx={{ color: "text.primary", fontSize: "11px", fontWeight: 500 }}
        >
          {firstItem}
        </Typography>
        {remaining > 0 && (
          <Typography
            variant="caption"
            sx={{ color: "text.tertiary", fontSize: "11px", pl: 0.5 }}
          >
            +{remaining} other{remaining > 1 ? "s" : ""}
          </Typography>
        )}
      </Box>
      <Popover
        open={open}
        anchorEl={anchorEl}
        onClose={() => setAnchorEl(null)}
        sx={{ pointerEvents: "none" }}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        disableRestoreFocus
        PaperProps={{
          onMouseEnter: cancelClose,
          onMouseLeave: scheduleClose,
          sx: {
            pointerEvents: "auto",
            p: 1.5,
            maxWidth: 320,
            maxHeight: 280,
            overflowY: "auto",
            borderRadius: "8px",
          },
        }}
      >
        <Typography
          variant="caption"
          fontWeight={600}
          sx={{ display: "block", mb: 1, color: "text.primary" }}
        >
          Added {label} ({items.length})
        </Typography>
        <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
          {items.map((item, idx) => {
            const text =
              typeof item === "string"
                ? item
                : item.name || item.eval_template_name || "—";
            return (
              <Typography
                key={idx}
                variant="caption"
                noWrap
                sx={{ color: "text.primary", fontSize: "11px" }}
              >
                {text}
              </Typography>
            );
          })}
        </Box>
      </Popover>
    </>
  );
};

HoverChipList.propTypes = {
  items: PropTypes.array,
  label: PropTypes.string,
  emptyText: PropTypes.string,
};

// ── Eval Chips ──

const EvalChips = ({ evals }) => (
  <HoverChipList items={evals} label="Evals" emptyText="None" />
);

EvalChips.propTypes = {
  evals: PropTypes.array,
};

// ── Filter Chips ──

// Date range and project are intrinsic to every task (project has its own
// column), so the Filters column shows only the user-applied filters.
const buildFilterChips = (filtersApplied) => {
  if (!filtersApplied) return [];
  const chips = [];

  const observationTypes =
    filtersApplied.observation_type || filtersApplied.observationType;
  if (observationTypes?.length) {
    observationTypes.forEach((t) => chips.push(`Type: ${t}`));
  }
  const spanAttributeFilters =
    filtersApplied.filters ||
    filtersApplied.span_attributes_filters ||
    filtersApplied.spanAttributesFilters;
  if (spanAttributeFilters?.length) {
    spanAttributeFilters.forEach((f) => {
      const key = f.columnId || f.column_id;
      if (!key) return;
      const op =
        f.filterConfig?.filterOp || f.filter_config?.filter_op || "equals";
      const rawVal =
        f.filterConfig?.filterValue ?? f.filter_config?.filter_value;
      const val = Array.isArray(rawVal) ? rawVal.join(", ") : rawVal ?? "";
      const isValuelessOp = op === "is_null" || op === "is_not_null";
      chips.push(
        isValuelessOp
          ? `${key} ${op.replace(/_/g, " ")}`
          : `${key} ${op} ${val}`,
      );
    });
  }
  [
    ["trace_id", "Trace"],
    ["span_id", "Span"],
    ["session_id", "Session"],
  ].forEach(([key, label]) => {
    const values = filtersApplied[key];
    const arr = Array.isArray(values) ? values : values ? [values] : [];
    arr.forEach((value) => {
      chips.push(`${label}: ${String(value).slice(0, 8)}…`);
    });
  });
  return chips;
};

const FilterSummary = ({ filtersApplied }) => {
  const chips = buildFilterChips(filtersApplied);
  return (
    <HoverChipList
      items={chips}
      label="Filters"
      emptyText="No Filters applied"
    />
  );
};

FilterSummary.propTypes = {
  filtersApplied: PropTypes.object,
};

// ── Main Component ──

const TaskListView = ({
  observeId = null,
  onCreateTask,
  onRowClick,
  _onEditTask,
  refreshKey,
}) => {
  const { role } = useAuthContext();
  const canCreateTask =
    RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role];
  const [searchQuery, setSearchQuery] = useState("");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  const [sorting, setSorting] = useState([{ id: "created_at", desc: true }]);
  const [rowSelection, setRowSelection] = useState({});
  const [deleteTarget, setDeleteTarget] = useState(null);
  const [deleteLoading, setDeleteLoading] = useState(false);
  const pageScopeRef = useRef(observeId);
  const queryPage = pageScopeRef.current === observeId ? page : 0;

  const debouncedSearch = useDebounce(searchQuery.trim(), 500);
  const queryClient = useQueryClient();

  // Fetch task list
  const apiEndpoint = observeId
    ? endpoints.project.getEvalTaskList
    : endpoints.project.getEvalTasksWithProjectName;

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: [
      "eval-tasks",
      observeId,
      queryPage,
      pageSize,
      debouncedSearch,
      sorting,
      refreshKey,
    ],
    queryFn: async ({ signal }) => {
      const params = {
        page_number: queryPage,
        page_size: pageSize,
      };
      if (observeId) params.project_id = observeId;
      if (debouncedSearch) params.name = debouncedSearch;

      // Map tanstack column IDs (camelCase) → backend column IDs (snake_case).
      // Backend expects snake_case sort keys; the DataTable column IDs are camelCase
      // for display consistency.
      const SORT_FIELD_MAP = {
        name: "name",
        projectName: "project_name",
        samplingRate: "sampling_rate",
        status: "status",
        created_at: "created_at",
        last_run: "last_run",
      };
      const rawSortId = sorting[0]?.id || "created_at";
      const sortField = SORT_FIELD_MAP[rawSortId] || rawSortId;
      const sortDir = sorting[0]?.desc ? "desc" : "asc";
      params.sort_params = JSON.stringify([
        { column_id: sortField, direction: sortDir },
      ]);

      return readEvalTaskListPage(
        ({ signal: requestSignal, timeout }) =>
          axios.get(apiEndpoint(), {
            params,
            signal: requestSignal,
            timeout,
          }),
        signal,
      );
    },
    // Keep a prior page visible only while paginating inside the same
    // project/workspace scope. A scope switch must never expose rows or totals
    // from the previous project while the new request is in flight.
    placeholderData: (previousData, previousQuery) =>
      previousQuery?.queryKey?.[0] === "eval-tasks" &&
      previousQuery.queryKey[1] === observeId
        ? previousData
        : undefined,
    structuralSharing: false,
    refetchInterval: (query) =>
      (query?.state?.data?.table || []).some(shouldPollTaskStatus)
        ? POLL_INTERVAL_MS
        : false,
    refetchIntervalInBackground: false,
  });

  const items = useMemo(
    () =>
      data?.table ||
      data?.tasks ||
      data?.results ||
      data?.data ||
      (Array.isArray(data) ? data : []),
    [data],
  );
  const total =
    data?.metadata?.total_rows ??
    data?.metadata?.total_count ??
    data?.total_rows ??
    data?.total ??
    data?.total_count ??
    items.length;

  useEffect(() => {
    pageScopeRef.current = observeId;
    setPage(0);
  }, [observeId]);

  const lastPage = Math.max(0, Math.ceil(total / pageSize) - 1);
  // Nothing exists yet (not a search that matched nothing).
  const isFirstRun = !isLoading && !isError && total === 0 && !debouncedSearch;

  // A task needs an Observe project. On the workspace-wide page, an empty
  // first run checks for one (same request and cache as the create form), so
  // a new org is sent to Observe setup instead of a form it cannot fill in.
  const { data: observeProjects, isSuccess: projectsLoaded } = useQuery({
    queryKey: ["project-list"],
    queryFn: () =>
      axios.get(endpoints.project.listProjects(), {
        params: { project_type: "observe" },
      }),
    select: (res) => res.data?.result?.projects,
    enabled: !observeId && isFirstRun,
  });
  const noObserveProjects =
    !observeId &&
    projectsLoaded &&
    Array.isArray(observeProjects) &&
    observeProjects.length === 0;

  // Shown under the first-run actions when Create task is disabled.
  let createTaskDisabledReason = canCreateTask
    ? undefined
    : VIEWER_CREATE_REASON;
  if (noObserveProjects) {
    createTaskDisabledReason = (
      <>
        <span>{NO_OBSERVE_PROJECT_REASON}</span>
        {!canCreateTask && <span> {VIEWER_CREATE_REASON}</span>}
      </>
    );
  }

  useEffect(() => {
    if (page > lastPage) setPage(lastPage);
  }, [lastPage, page]);

  const handleSortingChange = useCallback((nextSorting) => {
    setSorting(nextSorting);
    setPage(0);
  }, []);

  // Optimistically flip the row's status across every cached eval-tasks page
  // (the exact key carries page/sort/search) so the badge reacts on click.
  const optimisticRowStatus = async (taskId, status) => {
    await queryClient.cancelQueries({ queryKey: ["eval-tasks"] });
    const prev = queryClient.getQueriesData({ queryKey: ["eval-tasks"] });
    queryClient.setQueriesData({ queryKey: ["eval-tasks"] }, (old) =>
      old?.table
        ? {
            ...old,
            table: old.table.map((t) =>
              t.id === taskId ? { ...t, status } : t,
            ),
          }
        : old,
    );
    return { prev };
  };
  const rollbackRows = (ctx) =>
    ctx?.prev?.forEach(([key, data]) => queryClient.setQueryData(key, data));

  const { mutate: pauseTask } = useMutation({
    // {} body required — the request-contract interceptor drops a bodyless POST.
    mutationFn: (taskId) =>
      axios.post(endpoints.project.pauseEvalTask(taskId), {}),
    meta: { errorHandled: true },
    onMutate: (taskId) => optimisticRowStatus(taskId, "paused"),
    onError: (_e, _v, ctx) => {
      rollbackRows(ctx);
      enqueueSnackbar("Failed to pause task", { variant: "error" });
    },
    onSettled: () => refetch(),
  });

  const { mutate: resumeTask } = useResumeEvalTask({
    // pending (not running): resume re-queues, so the badge moves forward only.
    onMutate: (taskId) => optimisticRowStatus(taskId, "pending"),
    onError: (_e, _v, ctx) => {
      rollbackRows(ctx);
      enqueueSnackbar("Failed to resume task. It may have already finished.", {
        variant: "error",
      });
    },
    onSettled: () => refetch(),
  });

  // Delete mutation
  const handleDelete = useCallback(async () => {
    if (!deleteTarget) return;
    setDeleteLoading(true);
    try {
      const ids = Array.isArray(deleteTarget) ? deleteTarget : [deleteTarget];
      await axios.post(endpoints.project.markEvalsDeleted(), {
        eval_task_ids: ids.map((r) => r.id || r),
      });
      refetch();
      setDeleteTarget(null);
      setRowSelection({});
    } catch (error) {
      const message =
        error?.response?.data?.message ||
        error?.response?.data?.result?.message ||
        error?.response?.data?.detail ||
        (typeof error === "string" ? error : error?.message) ||
        "Failed to delete task";
      enqueueSnackbar(message, { variant: "error" });
      setDeleteTarget(null);
    } finally {
      setDeleteLoading(false);
    }
  }, [deleteTarget, refetch]);

  // Selected rows
  const selectedItems = useMemo(() => {
    return items.filter((item) => rowSelection[item.id]);
  }, [rowSelection, items]);

  const canManageTasks = Boolean(
    RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role],
  );

  // Columns
  const columns = useMemo(() => {
    const cols = [
      {
        id: "name",
        accessorKey: "name",
        header: "Task Name",
        meta: { flex: 1.2 },
        minSize: 180,
        cell: ({ getValue }) => (
          <Typography variant="body2" noWrap sx={{ fontWeight: 500 }}>
            {getValue()}
          </Typography>
        ),
      },
    ];

    // Show project name only when not filtered by project
    if (!observeId) {
      cols.push({
        id: "projectName",
        accessorKey: "project_name",
        header: "Project",
        size: 150,
        cell: ({ getValue }) => (
          <Typography variant="body2" noWrap sx={{ fontSize: "11px" }}>
            {getValue() || "—"}
          </Typography>
        ),
      });
    }

    cols.push(
      {
        id: "evalsApplied",
        accessorKey: "evals_applied",
        header: "Eval Metrics",
        size: 200,
        enableSorting: false,
        cell: ({ getValue }) => <EvalChips evals={getValue()} />,
      },
      {
        id: "filtersApplied",
        accessorKey: "filters_applied",
        header: "Filters",
        size: 180,
        enableSorting: false,
        cell: ({ getValue }) => <FilterSummary filtersApplied={getValue()} />,
      },
      {
        id: "samplingRate",
        accessorKey: "sampling_rate",
        header: "Sampling",
        size: 150,
        cell: ({ getValue, row }) => (
          <Typography variant="body2" sx={{ fontSize: "11px" }}>
            {compactSamplingLabel(row.original.sampling_policy, getValue())}
          </Typography>
        ),
      },
      {
        id: "status",
        accessorKey: "status",
        header: "Status",
        size: 140,
        cell: ({ getValue, row }) => {
          const status = getValue()?.toLowerCase();
          // Pause and Resume drive the trace workflow. A dataset task re-runs
          // from its own page.
          const isDatasetTask = Boolean(extractTaskDatasetSource(row.original));
          return (
            <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
              {status === "failed" && row.original.failure_reason ? (
                <Tooltip title={row.original.failure_reason} describeChild>
                  <span tabIndex={0}>
                    <StatusBadge status={status} />
                  </span>
                </Tooltip>
              ) : (
                <StatusBadge status={status} />
              )}
              {!isDatasetTask && status === "running" && (
                <Tooltip
                  title={
                    canManageTasks
                      ? "Pause task"
                      : "Viewers can't pause tasks. Ask a workspace admin for Member access."
                  }
                >
                  <span>
                    <IconButton
                      size="small"
                      disabled={!canManageTasks}
                      onClick={(e) => {
                        e.stopPropagation();
                        pauseTask(row.original.id);
                      }}
                      sx={{ p: 0.25 }}
                    >
                      <Iconify
                        icon="solar:pause-circle-linear"
                        width={14}
                        sx={{
                          color: canManageTasks
                            ? "text.secondary"
                            : "text.disabled",
                        }}
                      />
                    </IconButton>
                  </span>
                </Tooltip>
              )}
              {!isDatasetTask && isResumableTaskStatus(status) && (
                <Tooltip
                  title={
                    canManageTasks
                      ? "Resume task"
                      : "Viewers can't resume tasks. Ask a workspace admin for Member access."
                  }
                >
                  <span>
                    <IconButton
                      size="small"
                      disabled={!canManageTasks}
                      onClick={(e) => {
                        e.stopPropagation();
                        resumeTask(row.original.id);
                      }}
                      sx={{ p: 0.25 }}
                    >
                      <Iconify
                        icon="solar:play-circle-linear"
                        width={14}
                        sx={{
                          color: canManageTasks
                            ? "text.secondary"
                            : "text.disabled",
                        }}
                      />
                    </IconButton>
                  </span>
                </Tooltip>
              )}
            </Box>
          );
        },
      },
      {
        id: "created_at",
        accessorKey: "created_at",
        header: "Created",
        size: 110,
        cell: ({ getValue }) => {
          const val = getValue();
          if (!val) return null;
          try {
            return (
              <Typography variant="body2" noWrap sx={{ fontSize: "11px" }}>
                {formatDistanceToNow(new Date(val), { addSuffix: true })}
              </Typography>
            );
          } catch {
            return null;
          }
        },
      },
      {
        id: "last_run",
        accessorKey: "last_run",
        header: "Last Run",
        size: 110,
        cell: ({ getValue }) => {
          const val = getValue();
          if (!val)
            return (
              <Typography variant="caption" color="text.disabled">
                —
              </Typography>
            );
          try {
            return (
              <Typography variant="body2" noWrap sx={{ fontSize: "11px" }}>
                {formatDistanceToNow(new Date(val), { addSuffix: true })}
              </Typography>
            );
          } catch {
            return null;
          }
        },
      },
    );

    return cols;
  }, [canManageTasks, observeId, pauseTask, resumeTask]);

  return (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        overflow: "hidden",
        minHeight: 0,
      }}
    >
      {/* Top Controls — hidden on first run; the empty state has the action */}
      <Box
        sx={{
          display: isFirstRun ? "none" : "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: 1.5,
        }}
      >
        <Box
          sx={{
            display: isFirstRun ? "none" : "flex",
            alignItems: "center",
            gap: 1,
            // Phones: the search takes what is left beside the action
            // buttons instead of pushing them past the content gutter.
            flex: { xs: "1 1 0%", sm: "0 1 auto" },
            minWidth: { xs: 0, sm: "auto" },
          }}
        >
          <FormSearchField
            size="small"
            placeholder="Search tasks..."
            sx={{
              minWidth: { xs: 0, sm: "250px" },
              width: { xs: "100%", sm: "auto" },
              "& .MuiOutlinedInput-root": { height: "30px" },
            }}
            searchQuery={searchQuery}
            onChange={(e) => {
              setSearchQuery(e.target.value);
              setPage(0);
            }}
          />
        </Box>

        <Box sx={{ display: "flex", gap: 1, alignItems: "center", ml: "auto" }}>
          {selectedItems.length > 0 && (
            <>
              <Typography variant="caption" color="text.secondary">
                {selectedItems.length} selected
              </Typography>
              <Button
                size="small"
                variant="outlined"
                color="error"
                startIcon={
                  <Iconify icon="solar:trash-bin-trash-linear" width={14} />
                }
                onClick={() => setDeleteTarget(selectedItems.map((item) => item.id))}
                disabled={
                  !RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][
                    role
                  ]
                }
              >
                Delete
              </Button>
              <Button
                size="small"
                variant="outlined"
                onClick={() => setRowSelection({})}
              >
                Cancel
              </Button>
            </>
          )}
          {selectedItems.length === 0 && (
            <Button
              variant="contained"
              color="primary"
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              onClick={onCreateTask}
              disabled={
                !RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][
                  role
                ]
              }
            >
              Create task
            </Button>
          )}
        </Box>
      </Box>

      {/* Table */}
      {isError && (
        <Box
          role="alert"
          sx={{
            px: 1.5,
            py: 0.75,
            color: "warning.main",
            bgcolor: "warning.lighter",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          {QUERY_FAILED_RETRY_MESSAGE}
          <Button size="small" onClick={() => refetch()}>
            Retry
          </Button>
        </Box>
      )}
      {isFirstRun ? (
        <EmptyState
          icon="solar:checklist-minimalistic-linear"
          title="No tasks yet"
          description={
            noObserveProjects
              ? "A task runs evals on the traces in an Observe project. There are no Observe projects yet: send your first trace to create one."
              : "A task runs evals on your traces automatically, on new data or on a sample of what's already there."
          }
          action={
            noObserveProjects ? (
              <Button
                variant="contained"
                color="primary"
                size="small"
                component={RouterLink}
                href={paths.dashboard.observe}
              >
                Set up Observe
              </Button>
            ) : (
              <Button
                variant="contained"
                color="primary"
                size="small"
                startIcon={<Iconify icon="solar:add-linear" width={14} />}
                onClick={onCreateTask}
                disabled={!canCreateTask}
              >
                Create task
              </Button>
            )
          }
          secondaryAction={
            noObserveProjects ? (
              <Button
                variant="outlined"
                color="primary"
                size="small"
                startIcon={<Iconify icon="solar:add-linear" width={14} />}
                disabled
              >
                Create task
              </Button>
            ) : undefined
          }
          actionDisabledReason={createTaskDisabledReason}
          docsHref="https://docs.futureagi.com/docs/observe/features/evals"
        />
      ) : (
        <>
          <DataTable
            columns={columns}
            data={items}
            isLoading={isLoading}
            rowCount={total}
            sorting={sorting}
            onSortingChange={handleSortingChange}
            rowSelection={rowSelection}
            selectionScope={[observeId, queryPage, pageSize, searchQuery, debouncedSearch]}
            onRowSelectionChange={setRowSelection}
            onRowClick={(row) => onRowClick?.(row)}
            getRowId={(row) => row.id}
            enableSelection
            emptyMessage={
              isError
                ? QUERY_FAILED_RETRY_MESSAGE
                : `No tasks match “${debouncedSearch}”`
            }
          />

          {/* Pagination */}
          <DataTablePagination
            page={queryPage}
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

      {/* Delete confirmation */}
      {deleteTarget && (() => {
        const selectedForDelete = Array.isArray(deleteTarget)
          ? deleteTarget
          : [deleteTarget];
        const deleteCount = selectedForDelete.length;
        return (
          <DeleteConfirmation
            open={Boolean(deleteTarget)}
            selectedItems={selectedForDelete}
            title={
              deleteCount > 1 ? `Delete ${deleteCount} Tasks` : "Delete Task"
            }
            content={
              deleteCount > 1
                ? `Are you sure you want to delete the selected ${deleteCount} tasks? All evaluation results for them will also be deleted.`
                : "Are you sure you want to delete this task? All evaluation results for it will also be deleted."
            }
            onClose={() => setDeleteTarget(null)}
            onConfirm={handleDelete}
            isLoading={deleteLoading}
          />
        );
      })()}
    </Box>
  );
};

TaskListView.propTypes = {
  observeId: PropTypes.string,
  onCreateTask: PropTypes.func,
  onRowClick: PropTypes.func,
  _onEditTask: PropTypes.func,
  refreshKey: PropTypes.any,
};

export default TaskListView;
