import { ROW_HEIGHT } from "src/theme/sizes";
import { Box } from "@mui/material";
import { AgGridReact } from "ag-grid-react";
import "src/utils/ag-grid-setup";
import React, { useMemo, forwardRef, useRef, useEffect } from "react";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import { TitleCell } from "./knowledge-cells";
import DownloadFileCell from "./download-file-cell";
import { ProcessingStatusCell } from "../KnowledgeBaseData/CellRenderer";
import PropTypes from "prop-types";
import axios from "src/utils/axios";
import { endpoints } from "src/utils/axios";
import { format } from "date-fns";
import { formatFileSize } from "src/utils/utils";
import logger from "src/utils/logger";
import { APP_CONSTANTS } from "src/utils/constants";
import { withFile, withoutFile } from "./utils";

const cellCenterStyle = {
  display: "flex",
  alignItems: "center",
  height: "100%",
};

// Selection sources AG Grid uses when it (de)selects every row at once.
const SELECT_ALL_SOURCES = new Set([
  "apiSelectAll",
  "apiSelectAllFiltered",
  "apiSelectAllCurrentPage",
  "uiSelectAll",
  "uiSelectAllFiltered",
  "uiSelectAllCurrentPage",
  "keyboardSelectAll",
]);

// Source for our own changes that make the grid show the selection; their
// row events are not choices made by the user.
const GRID_SYNC_SOURCE = "apiSelectAll";

// A select-all the user started from the grid itself (header checkbox,
// Space on it, Ctrl/Cmd+A) rather than through our own api calls.
const isUserSelectAll = (source) =>
  SELECT_ALL_SOURCES.has(source) && !source.startsWith("api");

const SheetTableView = forwardRef((props, ref) => {
  const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.noHeaderBorder);
  const {
    loadedResult,
    selection,
    setSelection,
    canActOnSelection,
    clearSelection,
    onResultLoaded,
    debouncedSearchQuery,
    knowledgeId,
    setLastUpdatedDate,
    setStatus,
    setIsFetchingData,
    status,
  } = props;

  const isRefreshing = useRef(null);
  // Id of the most recent getRows request, and the datasource of the search
  // on screen. Only the latest request may replace the loaded result and
  // status, and only the active datasource may fill rows, so a late
  // response for an earlier search (even one equal to the current search) is
  // dropped.
  const requestSeq = useRef(0);
  const activeSource = useRef(null);
  // getRows outlives renders, so it reads the selection from here.
  const selectionRef = useRef(selection);
  selectionRef.current = selection;
  // A header click and the grid's own select-all for the same gesture are
  // settled together, once the grid has applied it.
  const pendingToggle = useRef(null);

  const refreshRowsManual = async () => {
    const totalPages = Object.keys(
      ref?.current?.api?.getCacheBlockState(),
    ).length;

    for (let p = 0; p < totalPages; p++) {
      try {
        const { data } = await axios.post(endpoints.knowledge.files, {
          kb_id: knowledgeId,
          page_number: p,
        });

        const rows = data?.result?.table_data ?? [];

        const transaction = {
          update: rows,
        };

        if (ref?.current?.api) {
          ref?.current?.api?.applyServerSideTransaction(transaction);
        }
        setStatus({
          status: data?.result?.status,
          status_count: data?.result?.status_count,
        });
      } catch (e) {
        logger.error("Failed to refresh rows", e);
      }
    }
  };

  const columnDefs = useMemo(
    () => [
      {
        headerName: "Title",
        field: "name",
        flex: 1,
        cellRenderer: TitleCell,
        columnId: "name",
      },
      {
        headerName: "File size",
        field: "file_size",
        flex: 1,
        columnId: "file_size",
        cellStyle: cellCenterStyle,
        valueFormatter: (params) =>
          params?.value ? formatFileSize(params?.value) : "",
      },
      {
        headerName: "Processing status",
        field: "status",
        columnId: "status",
        flex: 1,
        cellStyle: cellCenterStyle,
        cellRenderer: ProcessingStatusCell,
      },
      {
        headerName: "Updated",
        field: "updated",
        flex: 1,
        columnId: "updated_at",
        cellStyle: cellCenterStyle,
        valueFormatter: (params) =>
          params.value
            ? format(new Date(params.value), "dd/MM/yyyy, h:mm aaa")
            : "",
      },
      {
        headerName: "Updated by ",
        field: "updated_by",
        cellStyle: cellCenterStyle,
        flex: 1,
        columnId: "updated_by",
      },
      {
        headerName: "Download",
        colId: "download",
        sortable: false,
        cellStyle: cellCenterStyle,
        cellRenderer: ({ data }) =>
          data ? <DownloadFileCell file={data} knowledgeId={knowledgeId} /> : null,
      },
    ],
    [knowledgeId],
  );

  const defaultColDef = useMemo(
    () => ({
      suppressHeaderMenuButton: true,
      suppressHeaderContextMenu: true,
      lockVisible: true,
    }),
    [],
  );

  useEffect(() => {
    if (ref?.current?.api) {
      ref?.current?.api?.resetColumnState();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [knowledgeId]);

  const dataSource = useMemo(() => {
    const source = {
      getRows: async (params) => {
        const requestId = ++requestSeq.current;
        const isLatest = () => requestSeq.current === requestId;
        const isObsolete = () => activeSource.current !== source;
        setIsFetchingData(true);
        const { request } = params;

        const pageSize = request.endRow - request.startRow;
        const pageNumber = Math.floor(request.startRow / pageSize);

        const sort = request?.sortModel?.map(({ colId, sort }) => {
          const columnId = columnDefs.find(
            (columnDef) => columnDef.field === colId,
          )?.columnId;
          return {
            column_id: columnId,
            type: sort === "asc" ? "ascending" : "descending",
          };
        });

        try {
          const { data } = await axios.post(endpoints.knowledge.files, {
            search: debouncedSearchQuery ?? "",
            kb_id: knowledgeId,
            page_number: pageNumber,
            page_size: pageSize,
            sort: sort,
          });

          // A late response for an earlier search must not fill the grid.
          if (isObsolete()) {
            params.fail();
            return [];
          }

          const totalRows = data?.result?.total_rows ?? 0;
          // Only the latest request may replace the loaded result and status;
          // an older page of the same search still fills its rows.
          if (isLatest()) {
            const lastUpdated = data?.result?.last_updated;
            if (lastUpdated) {
              setLastUpdatedDate(lastUpdated);
            }

            const ids = data?.result?.matching_file_ids;
            const loaded =
              Array.isArray(ids) && ids.length === totalRows
                ? {
                    generation: requestId,
                    knowledgeId,
                    search: debouncedSearchQuery,
                    ids: [...ids],
                    total: totalRows,
                  }
                : null;
            loadedResult.current = loaded;
            onResultLoaded(loaded);

            if (data?.result?.status) {
              setStatus({
                status: data?.result?.status,
                status_count: data?.result?.status_count,
              });
            }
          }
          const rows = data?.result?.table_data ?? [];

          params.success({
            rowData: rows,
            rowCount: totalRows,
          });

          // Selected files that load later show as selected; rows outside
          // the selection, or no longer in the loaded result, never do.
          const listed = new Set(loadedResult.current?.ids);
          const chosen = new Set(
            selectionRef.current?.ids.filter((id) => listed.has(id)),
          );
          const toSelect = [];
          const displayedNodes = [];
          params.api.forEachNode((node) => {
            if (node.displayed) {
              displayedNodes.push(node);
            }
            if (chosen.has(node.data?.id) && !node.isSelected()) {
              toSelect.push(node);
            }
          });
          if (toSelect.length > 0) {
            params.api.setNodesSelected({
              nodes: toSelect,
              newValue: true,
              source: GRID_SYNC_SOURCE,
            });
          }

          if (displayedNodes?.length === 0) {
            setTimeout(() => {
              params?.api?.showNoRowsOverlay();
            }, 100);
          } else {
            setTimeout(() => {
              params?.api?.hideOverlay();
            }, 100);
          }
        } catch (error) {
          params.fail();
          if (!isLatest() || isObsolete()) return [];
          loadedResult.current = null;
          onResultLoaded(null);
          isRefreshing.current = null;
          setTimeout(() => {
            params?.api?.showNoRowsOverlay();
          }, 100);
        } finally {
          if (isLatest()) setIsFetchingData(false);
        }
        return [];
      },
      getRowId: (data) => data.id,
    };
    return source;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [debouncedSearchQuery, knowledgeId]);

  // A new search or knowledge base starts from nothing: until its own
  // response arrives, no earlier result (even one for the same search) can
  // back a selection, and no earlier datasource may fill rows.
  useEffect(() => {
    activeSource.current = dataSource;
    loadedResult.current = null;
  }, [dataSource, loadedResult]);

  // Select exactly the files of the loaded result. The grid's own select-all
  // is not used, so rows that join the search later stay unselected.
  const selectAllMatches = (api) => {
    const loaded = loadedResult.current;
    if (!canActOnSelection() || loaded.ids.length === 0) {
      clearSelection();
      return;
    }
    const wanted = new Set(loaded.ids);
    const loadedNodes = new Map();
    api?.forEachNode((node) => {
      const id = node.data?.id;
      if (wanted.has(id)) loadedNodes.set(id, node);
    });
    api?.deselectAll();
    api?.setNodesSelected({
      nodes: [...loadedNodes.values()],
      newValue: true,
      source: GRID_SYNC_SOURCE,
    });
    // List the files themselves only when every one of them is loaded.
    const ids = [...wanted];
    setSelection({
      all: true,
      ids,
      rows:
        loadedNodes.size === ids.length
          ? ids.map((id) => loadedNodes.get(id).data)
          : [],
    });
  };

  const isEverythingSelected = () =>
    Boolean(selection) &&
    selection.ids.length === loadedResult.current?.ids.length;

  // Settles a header click and the grid's own select-all together. A header
  // click toggles from the selection as it stood before the click: everything
  // selected clears, anything less selects every match. A select-all the grid
  // made by itself (Space, Ctrl/Cmd+A) is followed as the grid applied it.
  const scheduleToggle = (api, change) => {
    if (pendingToggle.current) {
      Object.assign(pendingToggle.current, change);
      return;
    }
    const pending = { ...change };
    pendingToggle.current = pending;
    setTimeout(() => {
      pendingToggle.current = null;
      let select = !pending.wasAll;
      if (!pending.headerClicked) {
        select = false;
        api?.forEachNode((node) => {
          if (node.displayed && node.isSelected()) select = true;
        });
      }
      if (select) {
        selectAllMatches(api);
      } else {
        clearSelection();
      }
    }, 0);
  };

  // Row clicks, checkbox clicks and shift-click ranges arrive one row at a
  // time; each is checked against the loaded result before it is kept.
  const onRowSelected = (event) => {
    // Bulk changes, ours or the grid's, are settled by scheduleToggle.
    if (SELECT_ALL_SOURCES.has(event?.source)) return;
    const row = event?.data;
    if (!row?.id) return;
    if (!event.node?.isSelected()) {
      setSelection((current) => withoutFile(current, row.id));
      return;
    }
    if (!canActOnSelection() || !loadedResult.current.ids.includes(row.id)) {
      clearSelection();
      return;
    }
    setSelection((current) => withFile(current, row));
  };

  useEffect(() => {
    // refresh rows if status is not completed
    let interval;
    if (status !== "Completed") {
      interval = setInterval(() => {
        refreshRowsManual();
      }, 10000);
    } else {
      // refresh rows manually once, after status is completed
      refreshRowsManual();
    }
    return () => clearInterval(interval);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status]);

  return (
    <Box
      component={"div"}
      className="ag-theme-quartz"
      sx={{
        flex: 1,
        height: 600,
        width: "100%",
      }}
    >
      <AgGridReact
        ref={ref}
        rowHeight={ROW_HEIGHT.default}
        defaultColDef={defaultColDef}
        theme={agTheme}
        columnDefs={columnDefs}
        rowSelection={{ mode: "multiRow" }}
        rowModelType="serverSide"
        serverSideStoreType="partial"
        suppressServerSideFullWidthLoadingRow={true}
        pagination={false}
        cacheBlockSize={10}
        // maxBlocksInCache={10}
        serverSideInitialRowCount={10}
        serverSideDatasource={dataSource}
        suppressContextMenu={true}
        getRowId={({ data }) => data.id}
        onColumnHeaderClicked={(event) => {
          if (event?.column?.colId !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN)
            return;
          scheduleToggle(event.api, {
            headerClicked: true,
            wasAll: isEverythingSelected(),
          });
        }}
        onRowSelected={onRowSelected}
        onSelectionChanged={(event) => {
          if (isUserSelectAll(event?.source)) scheduleToggle(event.api, {});
        }}
        onCellClicked={(event) => {
          if (
            event.column.getColId() === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN
          ) {
            const selected = event.node.isSelected();
            event.node.setSelected(!selected);
          }
        }}
        isApplyServerSideTransaction={() => true}
        suppressRowTransform={true}
        suppressAnimationFrame={true}
      />
    </Box>
  );
});

SheetTableView.displayName = "SheetTableView";

SheetTableView.propTypes = {
  loadedResult: PropTypes.shape({ current: PropTypes.object }).isRequired,
  selection: PropTypes.shape({
    all: PropTypes.bool,
    ids: PropTypes.arrayOf(PropTypes.string),
    rows: PropTypes.array,
  }),
  setSelection: PropTypes.func.isRequired,
  canActOnSelection: PropTypes.func.isRequired,
  clearSelection: PropTypes.func.isRequired,
  onResultLoaded: PropTypes.func.isRequired,
  setStatus: PropTypes.func,
  setLastUpdatedDate: PropTypes.func,
  debouncedSearchQuery: PropTypes.string,
  knowledgeId: PropTypes.string,
  setIsFetchingData: PropTypes.func,
  ref: PropTypes.any,
  status: PropTypes.string,
};

export default SheetTableView;
