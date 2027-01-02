import { useOptimizationAccess } from "src/hooks/useOptimizationAccess";
import { ROW_HEIGHT } from "src/theme/sizes";
import EmptyContent from "src/components/empty-content";
import { Box, Button, Typography } from "@mui/material";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import React, { useMemo, useRef, useState, useCallback } from "react";
import axios, { endpoints } from "src/utils/axios";
import logger from "src/utils/logger";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import SvgColor from "src/components/svg-color";
import {
  getOptimizationRunListColumnDef,
  normalizeDatasetOptimizationRun,
} from "./common";
import { useDatasetOptimizationStoreShallow } from "./states";
import OptimizationNameRenderer from "./CellRenderers/OptimizationNameRenderer";
import StatusCellRenderer from "./CellRenderers/StatusCellRenderer";
import PropTypes from "prop-types";
import StopOptimizationModal from "./StopOptimizationModal";
import EmptyLayout from "../../../components/EmptyLayout/EmptyLayout";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import ContentSkeleton from "src/components/content-skeleton";
import useDatasetAccess from "src/sections/common/Access/useDatasetAccess";
import { resolveDevelopDatasetAccess } from "../DataTab/dataAccessGate";

const NoRowsOverlay = ({ title }) => <EmptyContent title={title} />;

NoRowsOverlay.propTypes = {
  title: PropTypes.string,
};

const DatasetOptimizationRunList = ({
  columnId,
  datasetId,
  onCreateClick,
  onSelectOptimization,
}) => {
  const runAccess = useOptimizationAccess();
  const { role } = useAuthContext();
  const access = resolveDevelopDatasetAccess(
    useDatasetAccess(datasetId),
    Boolean(endpoints?.develop?.datasetAccess),
  );
  const canStartOptimization =
    !runAccess.blocked &&
    Boolean(RolePermission.DATASETS[PERMISSIONS.UPDATE][role]) &&
    (!datasetId || access?.can?.run !== false);
  const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.noHeaderBorder);
  const [page, setPage] = useState(1);
  const [pageLimit, setPageLimit] = useState(10);
  const [totalRows, setTotalRows] = useState(0);
  const [, setTotalPages] = useState(1);
  const queryClient = useQueryClient();
  const gridRef = useRef(null);
  const totalPagesRef = useRef(1);

  const { setOptimizationGridApi } = useDatasetOptimizationStoreShallow(
    (state) => ({
      setOptimizationGridApi: state.setOptimizationGridApi,
    }),
  );

  const checkQueryParams = useMemo(() => {
    // The list paginates with `limit` (ExtendedPageNumberPagination
    // page_size_query_param); `page_size` is not a contract query key.
    const params = { page: 1, limit: pageLimit };
    if (datasetId) params.dataset_id = datasetId;
    if (columnId) params.column_id = columnId;
    return params;
  }, [datasetId, columnId, pageLimit]);

  const {
    data: hasData,
    isLoading: isCheckingData,
    isError: isCheckError,
    error: checkError,
    refetch: refetchCheck,
  } = useQuery({
    queryKey: ["dataset-optimization-runs", datasetId, columnId, pageLimit, 1],
    queryFn: () =>
      axios.get(endpoints.develop.datasetOptimization.list, {
        params: checkQueryParams,
      }),
    select: (response) => {
      const total =
        response?.data?.metadata?.total_rows ??
        response?.data?.result?.metadata?.total_rows ??
        0;
      return total > 0;
    },
    staleTime: 30 * 1000,
    retry: false,
  });

  const dataSource = useMemo(
    () => ({
      getRows: async (params) => {
        const { request } = params;

        const pageSize = pageLimit ?? request?.endRow - request?.startRow;
        const pageNumber = Math.floor(request?.startRow / pageSize) + 1;

        const queryParams = {
          page: pageNumber,
          limit: pageSize,
        };

        if (datasetId) {
          queryParams.dataset_id = datasetId;
        }

        if (columnId) {
          queryParams.column_id = columnId;
        }

        const queryKey = [
          "dataset-optimization-runs",
          datasetId,
          columnId,
          pageSize,
          pageNumber,
        ];

        try {
          const { data } = await queryClient.fetchQuery({
            queryKey,
            queryFn: () =>
              axios.get(endpoints.develop.datasetOptimization.list, {
                params: queryParams,
              }),
          });

          const rows = (data?.table || data?.result?.table || []).map(
            normalizeDatasetOptimizationRun,
          );
          const total =
            data?.metadata?.total_rows ||
            data?.result?.metadata?.total_rows ||
            0;
          const calculatedTotalPages = Math.ceil(total / pageSize);
          setTotalRows(total);

          if (calculatedTotalPages !== totalPagesRef.current) {
            totalPagesRef.current = calculatedTotalPages;
            setTotalPages(calculatedTotalPages);
          }

          if (rows?.length === 0) {
            params.api.showNoRowsOverlay();
          } else {
            params.api.hideOverlay();
          }

          params.success({
            rowData: rows,
            rowCount: total,
          });
        } catch (error) {
          logger.error("Failed to fetch optimization runs:", error);
          params.fail();
          params.api.showNoRowsOverlay();
        }
      },
      getRowId: (data) => data.id,
    }),
    [queryClient, pageLimit, datasetId, columnId],
  );

  const columnDefs = useMemo(() => {
    return getOptimizationRunListColumnDef();
  }, []);

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      sortable: false,
      filter: false,
      resizable: true,
      suppressMenu: true,
      cellStyle: {
        display: "flex",
        justifyContent: "flex-start",
        alignItems: "center",
      },
    }),
    [],
  );

  const components = useMemo(
    () => ({
      optimizationNameRenderer: OptimizationNameRenderer,
      statusCellRenderer: StatusCellRenderer,
    }),
    [],
  );

  const onPaginationChanged = useCallback(() => {
    if (gridRef.current?.api) {
      const currentPage = gridRef?.current?.api.paginationGetCurrentPage();
      setPage(currentPage + 1);
    }
  }, []);

  const handlePageChange = (event, value) => {
    if (gridRef?.current?.api) {
      gridRef?.current?.api?.paginationGoToPage(value - 1);
    }
  };

  const handlePageLimitChange = (e) => {
    const newLimit = Number(e.target.value);
    setPageLimit(newLimit);
    setPage(1);

    if (gridRef.current?.api) {
      gridRef?.current?.api?.paginationGoToPage(0);
      gridRef?.current?.api?.refreshServerSide({ purge: true });
    }
  };

  const handleRowClick = (params) => {
    const target = params.event?.target;

    if (target?.closest(".optimization-run-detail-refresh-button")) {
      return;
    }

    onSelectOptimization?.(params.data.id);
  };
  const handleSuccessOfStop = () => {
    // W6 C6: after Stop (or a run that had already finished) the grid reads
    // the list again, not its cached page, so the row shows its real status.
    queryClient.removeQueries({ queryKey: ["dataset-optimization-runs"] });
    gridRef?.current?.api.refreshServerSide({ purge: false });
  };

  if (isCheckingData) {
    return (
      <Box
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          flex: 1,
        }}
      >
        <ContentSkeleton variant="rows" />
      </Box>
    );
  }

  if (isCheckError) {
    const status = checkError?.response?.status ?? checkError?.statusCode;
    const detail =
      checkError?.response?.data?.detail ||
      checkError?.response?.data?.result ||
      checkError?.response?.data?.message ||
      checkError?.message ||
      "Failed to load optimization runs.";
    return (
      <EmptyLayout
        icon="/assets/icons/navbar/ic_dash_tasks.svg"
        title={
          status === 403
            ? "Optimization is unavailable"
            : "Couldn't load optimization runs"
        }
        description={detail}
        action={
          status === 403 ? null : (
            <Button
              variant="outlined"
              size="small"
              onClick={() => refetchCheck()}
            >
              Retry
            </Button>
          )
        }
      />
    );
  }

  if (!hasData) {
    return (
      <EmptyLayout
        icon="/assets/icons/navbar/ic_dash_tasks.svg"
        title={
          onCreateClick
            ? "Ready to make your prompts smarter"
            : "No optimizations on this dataset yet"
        }
        description={
          onCreateClick
            ? "Run your first optimization to test, compare, and improve prompt performance."
            : "Optimizations started on this dataset are listed here."
        }
        link="https://docs.futureagi.com/docs/optimization"
        linkText="Check docs"
        action={
          onCreateClick ? (
            <Button
              variant="contained"
              color="primary"
              startIcon={
                <SvgColor
                  width={14}
                  sx={{ bgcolor: "primary.contrastText" }}
                  src="/assets/icons/navbar/ic_optimize.svg"
                />
              }
              onClick={onCreateClick}
              disabled={!canStartOptimization}
            >
              {runAccess.label("Run Optimization")}
            </Button>
          ) : null
        }
      />
    );
  }
  return (
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        padding: 2,
        paddingTop: 0,
        minHeight: 0,
      }}
    >
      {/* Header with Create Button */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          mb: 2,
        }}
      >
        <Typography variant="h6">Optimization Runs</Typography>
        {onCreateClick ? (
          <Button
            size="small"
            color="primary"
            variant="contained"
            startIcon={
              <SvgColor src="/assets/icons/navbar/ic_optimize.svg" width={14} />
            }
            onClick={onCreateClick}
            disabled={!canStartOptimization}
            sx={{
              py: 0.5,
              px: 1.5,
            }}
          >
            {runAccess.label("Optimize Prompts")}
          </Button>
        ) : null}
      </Box>

      {/* AG Grid */}
      <Box
        className="ag-theme-alpine"
        sx={{
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            height: "100%",
            "& .ag-root-wrapper": {
              height: "100% !important",
            },
          }}
        >
          <AgGridReact
            ref={gridRef}
            theme={agTheme}
            onGridReady={(params) => {
              setOptimizationGridApi(params.api);
            }}
            rowHeight={ROW_HEIGHT.twoLine}
            columnDefs={columnDefs}
            defaultColDef={defaultColDef}
            components={components}
            suppressServerSideFullWidthLoadingRow={true}
            suppressRowClickSelection={true}
            pagination={true}
            paginationPageSize={pageLimit}
            paginationPageSizeSelector={false}
            rowModelType="serverSide"
            serverSideDatasource={dataSource}
            maxBlocksInCache={1}
            cacheBlockSize={pageLimit}
            serverSideInitialRowCount={pageLimit}
            rowStyle={{ cursor: "pointer" }}
            suppressContextMenu
            onPaginationChanged={onPaginationChanged}
            suppressPaginationPanel={true}
            getRowId={(params) => params.data.id}
            onCellClicked={handleRowClick}
            noRowsOverlayComponent={() => (
              <NoRowsOverlay title="No optimization runs found" />
            )}
          />
        </Box>

        <DataTablePagination
          page={page - 1}
          pageSize={pageLimit}
          total={totalRows}
          leading={<StopOptimizationModal onSuccess={handleSuccessOfStop} />}
          onPageChange={(p) => handlePageChange(null, p + 1)}
          onPageSizeChange={(n) =>
            handlePageLimitChange({ target: { value: n } })
          }
        />
      </Box>
    </Box>
  );
};

DatasetOptimizationRunList.propTypes = {
  datasetId: PropTypes.string,
  columnId: PropTypes.string,
  onCreateClick: PropTypes.func.isRequired,
  onSelectOptimization: PropTypes.func,
};

export default DatasetOptimizationRunList;
