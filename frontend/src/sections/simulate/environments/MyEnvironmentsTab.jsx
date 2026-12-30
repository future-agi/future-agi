import { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { Box, Stack, Typography } from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { useQueryClient } from "@tanstack/react-query";
import {
  useMyEnvironments,
  useDeleteEnvironment,
  myEnvironmentsQueryKey,
  refreshAfterEnvironmentDelete,
} from "src/api/simulate-environments/environments";
import { deleteHarnessEnvironment } from "src/api/simulate-environments/harnessEnvironments";
import SelectionBar from "src/components/selection-bar";
import { ConfirmDialog } from "src/components/custom-dialog";
import { hasActiveFilters } from "src/api/simulate-environments/environmentListParams";
import { DEFAULT_PAGE_SIZE } from "./myEnvironments.constants";
import useEnvironmentFilters from "./hooks/useEnvironmentFilters";
import useDeleteRefusal from "./hooks/useDeleteRefusal";
import useSimulationAccess from "./hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "./workspace/workspace.constants";
import loadErrorDetail from "./helpers/loadErrorDetail";
import MyEnvironmentsTable from "./MyEnvironmentsTable";
import EnvironmentFilters from "./components/EnvironmentFilters";
import InlineBuildCatalog from "./buildDrawer/InlineBuildCatalog";
import EmptyState from "src/components/empty-state";

const NO_MATCH_MESSAGE = "No environments match these filters";

/**
 * Datasets-page pattern — a flex column that fills the remaining viewport
 * height so DataTablePagination inside MyEnvironmentsTable pins to the bottom
 * of the screen rather than floating right under the last row.
 */
export default function MyEnvironmentsTab({
  onBuild,
  onPickWay,
  onBrowseCatalogue,
  drawerOpen = false,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { canEdit } = useSimulationAccess();
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const { filters, setFilters } = useEnvironmentFilters();
  // A new filter starts from the first page, in the same render, so no request
  // asks for an old page the shorter result may not have.
  const changeFilters = (next) => {
    setPage(0);
    setFilters(next);
  };
  const {
    data,
    error,
    isLoading,
    isPending,
    isFetching,
    isError,
    isPlaceholderData,
    refetch,
  } = useMyEnvironments({ page, pageSize, filters });
  useEffect(() => {
    if (page === 0 || isFetching || isPlaceholderData) return;
    // The page we land on may be cached from before the list shrank (someone
    // else's delete invalidates nothing here), and still fresh, so it would be
    // shown as it was. Mark it stale first so switching to it refetches it.
    const moveTo = (target) => {
      queryClient.invalidateQueries({
        queryKey: myEnvironmentsQueryKey(target, pageSize, filters),
        exact: true,
      });
      setPage(target);
    };
    // An out-of-range page returns 404, not a fresh count. Its cached rows
    // still describe the list before the delete, so ask for the preceding page.
    if (error?.statusCode === 404) {
      moveTo(page - 1);
    } else if (!isError && data?.total != null) {
      const lastPage = Math.max(0, Math.ceil(data.total / pageSize) - 1);
      if (page > lastPage) moveTo(lastPage);
    }
  }, [
    queryClient,
    page,
    pageSize,
    filters,
    data,
    error,
    isFetching,
    isError,
    isPlaceholderData,
  ]);
  const filtersKey = JSON.stringify(filters);
  const settledFiltersKey = useRef(filtersKey);
  useEffect(() => {
    if (data && !isPlaceholderData) settledFiltersKey.current = filtersKey;
  }, [data, isPlaceholderData, filtersKey]);
  const filterLoading =
    Boolean(isPlaceholderData) && settledFiltersKey.current !== filtersKey;
  // Another page's rows never stand in for the one asked for: the table shows its skeleton.
  const rows = useMemo(
    () => (isPlaceholderData ? [] : data?.rows || []),
    [isPlaceholderData, data?.rows],
  );
  const total = filterLoading ? 0 : data?.total || 0;
  const loading = isLoading || isPending;
  const settled = !loading && !filterLoading;
  const filtering = hasActiveFilters(filters);
  // Nothing built yet: the first-run empty state, with no filter bar.
  // Keep showing the inline catalog if a background refetch fails after data already settled empty.
  const hasSettledData = data !== undefined;
  const firstRun =
    settled && (hasSettledData || !isError) && total === 0 && !filtering;
  // A failed initial load must read as an error, not as "no environments yet".
  const showError = isError && !loading && !hasSettledData && total === 0;

  const deleteEnvironment = useDeleteEnvironment();
  const { showDeleteRefusal, unlockConfirm } = useDeleteRefusal();
  const [selectedIds, setSelectedIds] = useState({});
  const [confirmBulkDelete, setConfirmBulkDelete] = useState(false);
  const [bulkDeleting, setBulkDeleting] = useState(false);

  const selectionScope = `${page}:${pageSize}:${filtersKey}`;
  useEffect(() => {
    setSelectedIds({});
  }, [selectionScope]);

  const selectedRows = useMemo(
    () => rows.filter((row) => Boolean(selectedIds[row.id])),
    [rows, selectedIds],
  );
  const rowSelection = useMemo(
    () => Object.fromEntries(selectedRows.map((row) => [row.id, true])),
    [selectedRows],
  );

  const handleBulkDelete = async () => {
    if (!canEdit || bulkDeleting || selectedRows.length === 0) return;
    const targets = selectedRows;
    setBulkDeleting(true);
    try {
      const results = await Promise.allSettled(
        targets.map((env) => deleteHarnessEnvironment(env.id)),
      );
      const deletedIds = targets
        .filter((_, idx) => results[idx].status === "fulfilled")
        .map((env) => env.id);
      const deletedCount = deletedIds.length;
      const failed = results
        .map((r, idx) =>
          r.status === "rejected" ? { env: targets[idx], error: r.reason } : null,
        )
        .filter(Boolean);

      if (deletedCount > 0) {
        refreshAfterEnvironmentDelete(queryClient, deletedIds);
      }

      if (failed.length === 0) {
        enqueueSnackbar(
          deletedCount === 1
            ? "Deleted 1 environment."
            : `Deleted ${deletedCount} environments.`,
          { variant: "success" },
        );
        setSelectedIds({});
      } else {
        const failedNames = failed.map((f) => f.env.name || f.env.id).join(", ");
        const summary =
          deletedCount > 0
            ? `Deleted ${deletedCount} of ${targets.length} environments. Couldn't delete: ${failedNames}.`
            : `Couldn't delete ${failed.length} environment${failed.length === 1 ? "" : "s"}: ${failedNames}.`;
        enqueueSnackbar(summary, {
          variant: deletedCount > 0 ? "warning" : "error",
        });
        setSelectedIds(
          Object.fromEntries(failed.map((f) => [f.env.id, true])),
        );
      }
      setConfirmBulkDelete(false);
    } finally {
      setBulkDeleting(false);
    }
  };

  const onOpen = (env) =>
    navigate(
      env.adapting
        ? paths.dashboard.simulate.environments.workspaceTab(env.id, "runs")
        : paths.dashboard.simulate.environments.detail(env.id),
    );
  const onRun = (env) =>
    env.design
      ? onOpen(env)
      : navigate(
          `${paths.dashboard.simulate.environments.detail(env.id)}?tab=scenarios`,
        );
  const onDelete = (env) => {
    if (!canEdit) return;
    deleteEnvironment.mutate(env.id, {
      onError: (error) => showDeleteRefusal(env.id, error),
    });
  };

  return (
    <Box
      sx={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
        px: 3,
        pb: 2,
      }}
    >
      {/* Not while the first page loads with no filter: an account with no
          environments would see the bar flash, then the first-run state. */}
      {!firstRun && !(loading && !filtering) && (
        <EnvironmentFilters
          value={filters}
          onChange={changeFilters}
          statusCounts={data?.statusCounts}
          shown={settled ? total : null}
          trailing={
            selectedRows.length > 0 ? (
              <SelectionBar
                count={selectedRows.length}
                onCancel={() => setSelectedIds({})}
                actions={[
                  {
                    label: "Delete",
                    icon: "solar:trash-bin-trash-linear",
                    onClick: () => {
                      if (!canEdit) return;
                      setConfirmBulkDelete(true);
                    },
                    disabled:
                      !canEdit || bulkDeleting || Boolean(isPlaceholderData),
                    tooltip: canEdit ? undefined : WORKSPACE_COPY.viewer.delete,
                  },
                ]}
              />
            ) : null
          }
        />
      )}
      {showError ? (
        <Box
          sx={{
            flex: 1,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          <Stack spacing={0.5} alignItems="center">
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              Couldn&apos;t load your environments.
            </Typography>
            <Typography
              sx={{
                typography: "s3",
                color: "text.subtitle",
                maxWidth: 480,
                textAlign: "center",
                overflowWrap: "anywhere",
              }}
            >
              {loadErrorDetail(error, "Something went wrong.")}
            </Typography>
            <Box sx={{ pt: 1 }}>
              <LoadingButton
                variant="outlined"
                size="small"
                loading={isFetching}
                onClick={() => refetch()}
              >
                Try again
              </LoadingButton>
            </Box>
          </Stack>
        </Box>
      ) : settled && total === 0 && filtering ? (
        // Clear is in the filter bar above.
        <EmptyState icon="solar:filter-linear" title={NO_MATCH_MESSAGE} />
      ) : firstRun ? (
        <InlineBuildCatalog
          onPickWay={(way) => (onPickWay ? onPickWay(way) : onBuild?.())}
          onBrowseCatalogue={onBrowseCatalogue}
          covered={drawerOpen}
        />
      ) : (
        <MyEnvironmentsTable
          rows={rows}
          total={total}
          page={page}
          pageSize={pageSize}
          onPageChange={setPage}
          onPageSizeChange={(n) => {
            setPageSize(n);
            setPage(0);
          }}
          isLoading={loading || Boolean(isPlaceholderData)}
          pending={!settled}
          onOpen={onOpen}
          onRun={onRun}
          onDelete={onDelete}
          rowSelection={rowSelection}
          onRowSelectionChange={(selection) => setSelectedIds(selection || {})}
          selectionScope={selectionScope}
        />
      )}
      <ConfirmDialog
        open={confirmBulkDelete && canEdit}
        onClose={() => {
          if (!bulkDeleting) setConfirmBulkDelete(false);
        }}
        closeDisabled={bulkDeleting}
        title={
          selectedRows.length === 1
            ? `Delete ${selectedRows[0].name}?`
            : `Delete ${selectedRows.length} environments?`
        }
        content={
          <Typography component="span" sx={{ typography: "s2" }}>
            {selectedRows.length === 1
              ? `This deletes ${selectedRows[0].name} and its saved scenarios and runs. This cannot be undone.`
              : `This deletes ${selectedRows.length} selected environments and their saved scenarios and runs. This cannot be undone.`}
          </Typography>
        }
        action={
          <LoadingButton
            size="small"
            variant="contained"
            color="error"
            loading={bulkDeleting}
            disabled={selectedRows.length === 0}
            onClick={handleBulkDelete}
            sx={{ paddingX: "24px" }}
          >
            Delete
          </LoadingButton>
        }
      />
      {unlockConfirm}
    </Box>
  );
}

MyEnvironmentsTab.propTypes = {
  onBuild: PropTypes.func,
  onPickWay: PropTypes.func,
  onBrowseCatalogue: PropTypes.func,
  drawerOpen: PropTypes.bool,
};
