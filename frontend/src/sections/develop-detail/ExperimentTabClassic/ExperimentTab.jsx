import { Box, Typography } from "@mui/material";
import React, { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router";
import { useQuery } from "@tanstack/react-query";
import PropTypes from "prop-types";
import axios, { endpoints } from "src/utils/axios";
import { DataTable, DataTablePagination } from "src/components/data-table";
import { useDebounce } from "src/hooks/use-debounce";
import { trackEvent, Events } from "src/utils/Mixpanel";
import { useUploadedRuns } from "src/api/develop/uploaded-runs";
import ExperimentTabEmptyState from "../ExperimentTab/ExperimentTabEmptyState";
import UploadedRunsGroup from "./UploadedRunsGroup";
import ListLoadError from "src/sections/common/ux/ListLoadError";
import {
  PAGE_SIZE,
  REFRESH_STATUSES,
  classicExperimentPath,
  useClassicExperimentColumns,
} from "./classicExperimentColumns";

// ── Component ────────────────────────────────────────────────────────

const ExperimentTab = React.forwardRef(
  ({ experimentSearch, setRowSelected, sdkRunShown, viewEntry }, ref) => {
    const { dataset } = useParams();
    const navigate = useNavigate();

    const [page, setPage] = useState(0);
    const [rowSelection, setRowSelection] = useState({});
    const refreshTimerRef = useRef(null);

    const debouncedSearch = useDebounce(experimentSearch, 400);

    // Reset page and selection when dataset or search changes
    useEffect(() => {
      setPage(0);
      setRowSelection({});
      setRowSelected?.([]);
    }, [dataset, debouncedSearch, setRowSelected]);

    // ── Data fetching ────────────────────────────────────────────────
    const {
      data: response,
      error,
      isError,
      isLoading,
      isPlaceholderData,
      isSuccess,
      refetch,
    } = useQuery({
      queryKey: ["experiment-list", dataset, page, debouncedSearch],
      queryFn: () =>
        axios.get(endpoints.develop.experiment.experimentListPaginated, {
          params: {
            dataset_id: dataset,
            page: page + 1,
            limit: PAGE_SIZE,
            search: debouncedSearch || undefined,
          },
        }),
      select: (res) => res?.data,
      placeholderData: (previousData, previousQuery) => {
        const [, prevDataset, , prevSearch] = previousQuery?.queryKey ?? [];
        if (prevDataset !== dataset || prevSearch !== debouncedSearch) {
          return undefined;
        }
        return previousData;
      },
      refetchOnWindowFocus: false,
    });

    // Clear selection while placeholder page rows are displayed so toolbar
    // actions (Re-Run / Delete / Compare) cannot fire on stale rows.
    useEffect(() => {
      if (isPlaceholderData) {
        setRowSelection({});
        setRowSelected?.([]);
      }
    }, [isPlaceholderData, setRowSelected]);

    const rows = response?.results || [];
    const totalCount = response?.count || 0;
    // Runs uploaded by the SDK, the CLI or a file are no experiments of the
    // app, so the list above never holds them: they are read on their own.
    const uploaded = useUploadedRuns(dataset);
    const uploadedRuns = (
      <UploadedRunsGroup uploaded={uploaded} search={debouncedSearch} />
    );

    // ── Auto-refresh when experiments are running ────────────────────
    const hasRunning = rows.some((r) => REFRESH_STATUSES.has(r.status));

    useEffect(() => {
      if (hasRunning) {
        refreshTimerRef.current = setInterval(() => refetch(), 10000);
      }
      return () => {
        if (refreshTimerRef.current) {
          clearInterval(refreshTimerRef.current);
          refreshTimerRef.current = null;
        }
      };
    }, [hasRunning, refetch]);

    // ── Expose refresh + clear to parent via ref ─────────────────────
    React.useImperativeHandle(
      ref,
      () => ({
        refreshExperimentTab: () => {
          refetch();
          setRowSelection({});
          setRowSelected([]);
        },
        clearRowSelection: () => {
          setRowSelection({});
          setRowSelected([]);
        },
      }),
      [refetch, setRowSelected],
    );

    // ── Selection sync ───────────────────────────────────────────────
    const handleRowSelectionChange = useCallback(
      (sel, selected) => {
        if (isPlaceholderData) return;
        setRowSelection(sel);
        setRowSelected(selected);
      },
      [isPlaceholderData, setRowSelected],
    );

    // ── Row click → navigate ─────────────────────────────────────────
    const handleRowClick = useCallback(
      (row) => {
        if (isPlaceholderData) return;
        trackEvent(Events.expSelected, {
          datasetId: row.dataset,
          experimentName: row.name,
        });
        navigate(classicExperimentPath(row, dataset));
      },
      [dataset, isPlaceholderData, navigate],
    );

    // ── Columns (TanStack format → DataTable) ────────────────────────
    const columns = useClassicExperimentColumns(refetch, { isPlaceholderData });

    // ── Read error ───────────────────────────────────────────────────
    // A failed read is not an empty list: with no experiments loaded to
    // show, say the read failed and offer a retry.
    if (isError && rows.length === 0) {
      return (
        <Box sx={{ flex: 1, p: 1.5 }}>
          <ListLoadError
            thing="experiments"
            error={error}
            onRetry={() => refetch()}
          />
        </Box>
      );
    }

    // ── Empty state ──────────────────────────────────────────────────
    // Only after a read that succeeded and came back empty.
    if (isSuccess && rows.length === 0 && !debouncedSearch) {
      if (uploaded.runs.length) {
        return (
          <Box sx={{ flex: 1, p: 1.5 }}>
            {uploadedRuns}
            <Typography variant="s2" color="text.secondary">
              No experiments run in the app yet.
            </Typography>
          </Box>
        );
      }
      return <ExperimentTabEmptyState sdkRunShown={sdkRunShown} />;
    }

    return (
      <Box
        data-testid="classic-experiments-list"
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          p: "12px",
          overflow: "hidden",
        }}
      >
        {viewEntry}
        {uploadedRuns}
        <DataTable
          columns={columns}
          data={rows}
          isLoading={isLoading}
          rowCount={totalCount}
          enableSelection={!isPlaceholderData}
          rowSelection={isPlaceholderData ? {} : rowSelection}
          selectionScope={[
            dataset,
            page,
            PAGE_SIZE,
            experimentSearch,
            debouncedSearch,
          ]}
          onRowSelectionChange={handleRowSelectionChange}
          onRowClick={isPlaceholderData ? undefined : handleRowClick}
          getRowId={(row) => row.id}
          emptyMessage={
            debouncedSearch
              ? "No experiments match your search"
              : "No experiments yet"
          }
        />

        <DataTablePagination
          page={page}
          pageSize={PAGE_SIZE}
          total={totalCount}
          onPageChange={setPage}
          pageSizeOptions={[PAGE_SIZE]}
        />
      </Box>
    );
  },
);

ExperimentTab.displayName = "ExperimentTab";

ExperimentTab.propTypes = {
  experimentSearch: PropTypes.string,
  setRowSelected: PropTypes.func.isRequired,
  setCurrentTab: PropTypes.func,
  // an SDK run's panel is shown above the table (the page's run= parameter)
  sdkRunShown: PropTypes.bool,
  // the line that leads to the runs view, over the rows (ExperimentTabSwitch)
  viewEntry: PropTypes.node,
};

export default ExperimentTab;
