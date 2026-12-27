import { Box, Button, Typography } from "@mui/material";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import "src/styles/clean-data-table.css";
import React, { useMemo, useState, useEffect } from "react";
import { useParams } from "react-router-dom";
import { readQuery, endpoints } from "src/utils/axios";
import PropTypes from "prop-types";
import { getRandomId } from "src/utils/utils";
import "./tracesTab.css";

import {
  AllowedGroups,
  applyQuickFilters,
  generateTraceFilterDefinition,
  getTraceListColumnDefs,
  statusBar,
} from "./common";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import {
  ComplexFilterPanel,
  inventoryToCatalogProps,
} from "src/components/filter";
import { useDebounce } from "src/hooks/use-debounce";
import { Events, trackEvent } from "src/utils/Mixpanel";
import useReverseEvalFilters from "src/hooks/use-reverse-eval-filters";
import NumberQuickFilterPopover from "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover";
import { getFilterExtraProperties } from "../../../utils/prototypeObserveUtils";
import { generateAnnotationColumnsForTracing } from "src/sections/projects/LLMTracing/common";
import { useShallowToggleAnnotationsStore } from "src/sections/agents/store";
import { getListTotalState } from "src/sections/projects/LLMTracing/listTotalMetadata";
import { parsePrototypeTraceListResponse } from "src/api/project/telemetry-list-contract";
import { useRunInsightAttributeKeys } from "./useRunInsightAttributeKeys";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";
import { readRunInsightListPage } from "../run_insight_list_read";
import {
  FILTER_VALUE_SEARCH_DEBOUNCE_MS,
  INTERACTIVE_TABLE_PAGE_SIZE,
} from "src/config/runtime_limits";

const FILTER_CATEGORY_LABELS = { attribute: "Attributes" };

const defaultFilter = {
  column_id: "",
  filter_config: {
    filter_type: "",
    filter_op: "",
    filter_value: "",
  },
};

const normalizeTraceListPayload = (payload) => {
  const normalized = parsePrototypeTraceListResponse(payload);
  const metadata = normalized.metadata;
  const totalState = getListTotalState(metadata);

  return {
    ...normalized,
    ...totalState,
  };
};

const EMPTY_AGGREGATES = {
  total_traces: 0,
  total_cost: 0,
  avg_cost: 0,
  avg_tokens: 0,
  avg_latency: 0,
};

function TraceAggregates({ aggregates }) {
  const safe = aggregates || EMPTY_AGGREGATES;
  const totalTraces = Number(safe.total_traces) || 0;
  const totalCost = Number(safe.total_cost) || 0;
  const avgCost = Number(safe.avg_cost) || 0;
  const avgTokens = Number(safe.avg_tokens) || 0;
  const avgLatency = Number(safe.avg_latency) || 0;

  const items = [
    {
      label: "Traces",
      value: Math.round(totalTraces).toLocaleString(),
    },
    {
      label: "Total cost",
      value: `$${totalCost.toFixed(4)}`,
    },
    {
      label: "Avg cost / trace",
      value: `$${avgCost.toFixed(4)}`,
    },
    {
      label: "Avg tokens / trace",
      value: Math.round(avgTokens).toLocaleString(),
    },
    {
      label: "Avg latency",
      value: `${Math.round(avgLatency).toLocaleString()}ms`,
    },
  ];

  return (
    <Box
      data-testid="trace-aggregates-bar"
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "repeat(2, minmax(0, 1fr))",
          md: "repeat(5, minmax(0, 1fr))",
        },
        gap: 1,
        mb: 1.5,
      }}
    >
      {items.map((item) => (
        <Box
          key={item.label}
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            px: 1.25,
            py: 1,
            minWidth: 0,
          }}
        >
          <Typography
            noWrap
            variant="subtitle2"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {item.value}
          </Typography>
          <Typography noWrap variant="caption" color="text.secondary">
            {item.label}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}

TraceAggregates.propTypes = {
  aggregates: PropTypes.shape({
    total_traces: PropTypes.number,
    total_cost: PropTypes.number,
    avg_cost: PropTypes.number,
    avg_tokens: PropTypes.number,
    avg_latency: PropTypes.number,
  }),
};

const TraceTab = React.forwardRef(
  (
    {
      columns,
      setColumns,
      setTraceDetailDrawerOpen,
      filterOpen,
      selectedTraceIds,
      setFilterOpen,
      setIsFilterApplied,
    },
    gridApiRef,
  ) => {
    const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.borderless);
    const { projectId, runId } = useParams();
    const [openQuickFilter, setOpenQuickFilter] = useState(null);
    const [readError, setReadError] = useState(null);
    const [aggregates, setAggregates] = useState(null);

    const [filters, setFilters] = useState([
      { ...defaultFilter, id: getRandomId() },
    ]);

    const { attributeKeys: evalAttributes, inventoryControlProps } =
      useRunInsightAttributeKeys(projectId);
    const [filterAnchorEl, setFilterAnchorEl] = useState(null);

    const [filterDefinition, setFilterDefinition] = useState(() => {
      return generateTraceFilterDefinition(columns, evalAttributes, filters);
    });

    // const filterDefinition = useMemo(
    //   () => generateTraceFilterDefinition(columns),
    //   [columns],
    // );
    const { showMetricsIds, reset: resetMetricIds } =
      useShallowToggleAnnotationsStore((state) => ({
        showMetricsIds: state.showMetricsIds,
        reset: state.reset,
      }));
    useEffect(() => {
      // Attribute pages are cumulative and de-duplicated. Rebuilding from all
      // loaded pages appends new dependents, while `filters` preserves the
      // selected attribute and its chosen scalar editor type.
      setFilterDefinition(
        generateTraceFilterDefinition(columns, evalAttributes, filters),
      );
    }, [columns, evalAttributes, filters]);

    const reversePrimaryEvalColumnIds = useMemo(() => {
      return columns.filter((c) => c?.reverseOutput).map((c) => c.id);
    }, [columns]);

    const validatedFilters = useReverseEvalFilters(
      filters,
      reversePrimaryEvalColumnIds,
      getFilterExtraProperties,
    );

    const debouncedValidatedFilters = useDebounce(
      validatedFilters,
      FILTER_VALUE_SEARCH_DEBOUNCE_MS,
    );

    useEffect(() => {
      setIsFilterApplied(debouncedValidatedFilters?.length || 0);
      trackEvent(Events.filterApplied);
    }, [debouncedValidatedFilters, setIsFilterApplied]);

    // Grid Options
    const defaultColDef = {
      filter: false,
      resizable: true,
      flex: 1,
      suppressMovable: true,
      minWidth: 200,
      sortable: false,
      cellStyle: {
        padding: 0,
      },
      cellRendererParams: {
        applyQuickFilters: applyQuickFilters(
          setFilters,
          setOpenQuickFilter,
          setFilterOpen,
        ),
      },
    };

    const { columnDefs } = useMemo(() => {
      // Case 1: If columns are empty, return default columnDefs
      if (!columns || columns.length === 0) {
        return {
          columnDefs: [
            {
              headerName: "Column 1",
              field: "name",
              flex: 1,
            },
            {
              headerName: "Column 2",
              field: "trace_id",
              flex: 1,
            },
            {
              headerName: "Column 3",
              field: "duration",
              flex: 1,
            },
            {
              headerName: "Column 4",
              field: "status",
              flex: 1,
            },
            {
              headerName: "Column 5",
              field: "status",
              flex: 1,
            },
          ],
          bottomRow: [],
        };
      }

      // Case 2: Columns exist → proceed with grouping and dynamic defs
      const grouping = {};
      const bottomRowObj = {};

      for (const eachCol of columns) {
        if (eachCol?.groupBy) {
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
        grouping["Annotation Metrics"],
        showMetricsIds,
      );
      delete grouping["Annotation Metrics"];

      const columnDefsResult = Object.entries(grouping).map(([group, cols]) => {
        if (!AllowedGroups.includes(group) && cols.length === 1) {
          const c = cols[0];
          bottomRowObj[c?.id] = c?.average ? `${c?.average}` : null;
          return getTraceListColumnDefs(c);
        } else {
          return {
            headerName: group,
            children: cols.map((c) => {
              bottomRowObj[c?.id] = c?.average ? `Average ${c?.average}` : null;
              return getTraceListColumnDefs(c);
            }),
          };
        }
      });
      if (annotationColumns.length > 0) {
        for (const group of annotationColumns) {
          if (group.children) {
            columnDefsResult.push(...group.children);
          } else {
            columnDefsResult.push(group);
          }
        }
      }
      return {
        columnDefs: columnDefsResult,
        bottomRow: [
          {
            ...bottomRowObj,
          },
        ],
      };
    }, [columns, showMetricsIds]);
    useEffect(() => {
      return () => resetMetricIds();
    }, [resetMetricIds]);

    const dataSource = useMemo(
      () => ({
        getRows: async (params) => {
          try {
            const { request } = params;

            const pageNumber = Math.floor(
              request.startRow / INTERACTIVE_TABLE_PAGE_SIZE,
            );

            const results = await readRunInsightListPage(
              ({ signal, timeout }) =>
                readQuery(endpoints.project.getTraceList(), {
                  signal,
                  timeout,
                  params: {
                    project_version_id: runId,
                    page_number: pageNumber,
                    trace_ids: selectedTraceIds.join(","),
                    page_size: INTERACTIVE_TABLE_PAGE_SIZE,
                    filters: JSON.stringify(debouncedValidatedFilters),
                  },
                }),
            );
            const res = normalizeTraceListPayload(results.data);
            if (pageNumber === 0 || res.aggregates != null) {
              setAggregates(res.aggregates ?? null);
            }
            const columns = res.columnConfig.map((o) => ({
              ...o,
              id: o.id,
            }));
            setColumns(columns);

            params.api.totalRowCount = res.totalRowCount;
            params.api.totalRowCountLowerBound = res.totalRowCountLowerBound;
            params.api.totalRowCountIsLowerBound =
              res.totalRowCountIsLowerBound;
            const successPayload = { rowData: res.table };
            if (!res.totalRowCountIsLowerBound) {
              successPayload.totalRows = res.totalRows;
            }
            setReadError(null);
            params.success(successPayload);
          } catch {
            setAggregates(null);
            setReadError(QUERY_FAILED_RETRY_MESSAGE);
            params.fail();
          }
        },
        getRowId: ({ data }) => {
          return data.trace_id;
        },
      }),
      [debouncedValidatedFilters, runId, selectedTraceIds, setColumns],
    );

    return (
      <>
        <Box ref={setFilterAnchorEl} sx={{ height: 0 }} />
        <ComplexFilterPanel
          anchorEl={filterAnchorEl}
          open={Boolean(filterOpen && filterAnchorEl)}
          onClose={() => setFilterOpen(false)}
          filters={filters}
          setFilters={setFilters}
          filterDefinition={filterDefinition}
          defaultFilter={defaultFilter}
          projectId={projectId}
          // Values come from the traces vocabulary; custom attributes are read from
          // the span attribute inventory, as the old filter did.
          source="traces"
          attributeSource="spans"
          freeSoloValues
          categoryLabels={FILTER_CATEGORY_LABELS}
          {...inventoryToCatalogProps(inventoryControlProps)}
        />
        <Box
          sx={{
            padding: "12px",
            flex: 1,
          }}
        >
          {aggregates && <TraceAggregates aggregates={aggregates} />}
          {readError && (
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
              {readError}
              <Button
                size="small"
                onClick={() => {
                  setReadError(null);
                  gridApiRef?.current?.api?.refreshServerSide({ purge: false });
                }}
              >
                Retry
              </Button>
            </Box>
          )}
          <AgGridReact
            ref={gridApiRef}
            theme={agTheme}
            columnDefs={columnDefs}
            defaultColDef={defaultColDef}
            pagination={false}
            cacheBlockSize={INTERACTIVE_TABLE_PAGE_SIZE}
            maxBlocksInCache={10}
            suppressRowClickSelection={true}
            rowModelType="serverSide"
            suppressServerSideFullWidthLoadingRow={true}
            serverSideInitialRowCount={INTERACTIVE_TABLE_PAGE_SIZE}
            serverSideDatasource={dataSource}
            onRowClicked={(event) => {
              setTraceDetailDrawerOpen({
                traceId: event.data.trace_id,
                filters: validatedFilters,
                data: event.data,
              });
            }}
            getRowId={({ data }) => {
              return data.trace_id;
            }}
            className="trace-tab-grid clean-data-table"
            statusBar={statusBar}
          />
        </Box>
        <NumberQuickFilterPopover
          open={Boolean(openQuickFilter)}
          filterData={openQuickFilter}
          onClose={() => setOpenQuickFilter(null)}
          setFilters={setFilters}
        />
      </>
    );
  },
);

TraceTab.displayName = "TraceTab";

TraceTab.propTypes = {
  columns: PropTypes.array,
  setColumns: PropTypes.func,
  setTraceDetailDrawerOpen: PropTypes.func,
  filterOpen: PropTypes.bool,
  selectedTraceIds: PropTypes.array,
  setFilterOpen: PropTypes.func,
  setIsFilterApplied: PropTypes.func,
};

export default TraceTab;
