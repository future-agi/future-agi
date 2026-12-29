import { getRandomId, safeParse } from "src/utils/utils";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { AnnotationLabelTypes, PROJECT_SOURCE } from "src/utils/constants";
import { SpanTypes } from "src/utils/constant";
import CustomTraceHeaderRenderer from "./Renderers/CustomTraceHeaderRenderer";
import {
  getAnnotationMetricFilterDefinition,
  getAttributesDefinition,
  getEvaluationMetricFilterDefinition,
  getSystemMetricFilterDefinition,
} from "../../../utils/prototypeObserveUtils";
import { avoidDuplicateFilterSet } from "../../../components/ComplexFilter/common";
import logger from "src/utils/logger";
import _ from "lodash";
import React from "react";
import { Skeleton } from "@mui/material";
import CustomTraceRenderer from "./Renderers/CustomTraceRenderer";
import { RENDERER_CONFIG } from "./Renderers/common";
import { NameCell } from "./Renderers";
import IPOPCell from "./Renderers/IPOPCell";
import IPOPTooltipComponent from "./Renderers/IPOPTooltipComponent";
import { isCellValueEmpty } from "src/components/table/utils";
import AnnotationHeaderCellRenderer from "../../agents/CallLogs/AnnotationHeaderCellRenderer";
import NewAnnotationCellRenderer from "../../agents/NewAnnotationCellRenderer";
import { buildApiFilterFromPanelRow } from "src/api/contracts/filter-contract";
import { evalColumnMinWidth } from "./evalCellModel";
import {
  CONTENT_UNAVAILABLE_VALUE,
  isSideUnavailable,
} from "src/components/traceDetailDrawer/contentUnavailable";
import { getLlmCellText } from "./formatters";

// Normalize config object keys from snake_case to camelCase while preserving
// id values as snake_case. Shared by the trace and span grids. Dedup by id: the
// spans config can list a column twice → AG Grid would otherwise mint a phantom
// `<id>_1` column.
export const normalizeConfigKeys = (config) => {
  if (!Array.isArray(config)) return config;
  const seen = new Set();
  const out = [];
  for (const obj of config) {
    const result = {};
    for (const [key, value] of Object.entries(obj)) {
      result[key.replace(/_([a-z])/g, (_, c) => c.toUpperCase())] = value;
    }
    if (result.id != null) {
      if (seen.has(result.id)) continue;
      seen.add(result.id);
    }
    out.push(result);
  }
  return out;
};

export const AllowedGroups = [
  "Evaluation Metrics",
  "Annotation Metrics",
  "Custom Columns",
];

export const mergeCellStyle =
  (colDef, overrides = {}) =>
  (params) => {
    const baseStyle =
      typeof colDef.cellStyle === "function"
        ? colDef.cellStyle(params) || {}
        : colDef.cellStyle || {};
    return { ...baseStyle, ...overrides };
  };

export const generateObserveTraceFilterDefinition = (
  columns,
  attributes,
  existingFilter,
  source = null,
) => {
  const finalDefinition = [
    {
      propertyName: "Trace Id",
      propertyId: "trace_id",
      filterType: {
        type: "text",
      },
      maxUsage: 1,
    },
    {
      propertyName: "Trace Name",
      propertyId: "trace_name",
      filterType: {
        type: "text",
      },
      maxUsage: 1,
    },
    {
      propertyName: "Node Type",
      propertyId: "node_type",
      maxUsage: 1,
      multiSelect: true,
      filterType: {
        type: "option",
        options: [...SpanTypes],
      },
    },
    {
      propertyName: "startTime",
      propertyId: "start_time",
      filterType: {
        type: "date",
      },
    },
    {
      propertyName: "userId",
      propertyId: "user_id",
      filterType: {
        type: "text",
      },
    },
    {
      propertyName: "Status",
      propertyId: "status",
      filterType: {
        type: "option",
        options: [
          { label: "OK", value: "OK" },
          { label: "Error", value: "ERROR" },
          { label: "Unset", value: "UNSET" },
        ],
      },
    },
  ];

  const updatedFilterDefinition =
    source === PROJECT_SOURCE.SIMULATOR ? [] : finalDefinition;

  const attributeDef = getAttributesDefinition(attributes, existingFilter);
  updatedFilterDefinition.filter((def) => def?.propertyName !== "Attribute");
  updatedFilterDefinition.push(...attributeDef);
  const evaluationMetricDef = getEvaluationMetricFilterDefinition(columns);
  updatedFilterDefinition.push(...evaluationMetricDef);
  if (source === PROJECT_SOURCE.SIMULATOR) {
    const systemMetricDef = getSystemMetricFilterDefinition();
    updatedFilterDefinition.push(...systemMetricDef);
  }
  const annotationMetricDef = getAnnotationMetricFilterDefinition(columns);
  updatedFilterDefinition.push(...annotationMetricDef);

  return updatedFilterDefinition;
};

export const generateSpanObserveFilterDefinition = (
  columns,
  attributes,
  existingFilter,
) => {
  const finalDefinition = [
    {
      propertyName: "Trace Id",
      propertyId: "trace_id",
      maxUsage: 1,
      filterType: {
        type: "text",
      },
    },
    {
      propertyName: "Span Name",
      propertyId: "span_name",
      filterType: {
        type: "text",
      },
      maxUsage: 1,
    },
    {
      propertyName: "Span Id",
      propertyId: "span_id",
      maxUsage: 1,
      filterType: {
        type: "text",
      },
    },
    {
      propertyName: "Node Type",
      propertyId: "node_type",
      maxUsage: 1,
      multiSelect: true,
      filterType: {
        type: "option",
        options: [...SpanTypes],
      },
    },
  ];

  const evaluationMetricDef = getEvaluationMetricFilterDefinition(columns);
  finalDefinition.push(...evaluationMetricDef);

  const attributeDef = getAttributesDefinition(attributes, existingFilter);
  finalDefinition.filter((def) => def?.propertyName !== "Attribute");
  finalDefinition.push(...attributeDef);

  const annotationMetricDef = getAnnotationMetricFilterDefinition(columns);
  finalDefinition.push(...annotationMetricDef);

  return finalDefinition;
};

const NUMBER_FILTER_FIELDS = [
  "Median Input Tokens",
  "Median Output Tokens",
  "Median Cost",
  "Median Latency",
];

const DATE_FILTER_FIELDS = ["Last Used", "First Used", "Start Time"];

export const applyQuickFilters =
  (setFilters, openQuickFilter, _setFilterOpen) =>
  ({ col, value, filterAnchor }) => {
    let filter = null;
    const registryId =
      col?.propertyId || col?.property_id || col?.registryId || undefined;
    const registryIdentity = registryId ? { registryId } : {};

    // Early return for number fields with popup
    if (NUMBER_FILTER_FIELDS.includes(col.name)) {
      openQuickFilter({
        filterAnchor,
        value,
        filter: {
          column_id: col.id,
          ...registryIdentity,
          // The popover renders "Where <display_name> is"; without it the
          // heading reads "Where value is".
          display_name: col.name,
          filter_config: {
            filter_type: "number",
            filter_op: "equals",
            filter_value: [value, ""],
          },
          _meta: {
            parentProperty: col.id,
          },
          id: getRandomId(),
        },
      });
      return;
    }

    if (col.groupBy === "System Metrics") {
      openQuickFilter({
        filterAnchor,
        value,
        filter: {
          column_id: col.id,
          // FilterChips looks labels up at the top level; these are nested.
          display_name: col.name,
          filter_config: {
            filter_type: "number",
            filter_op: "equals",
            filter_value: [value, ""],
            col_type: "SYSTEM_METRIC",
          },
          _meta: {
            parentProperty: "System Metrics",
            "System Metrics": col.id,
          },
          id: getRandomId(),
        },
      });
      return;
    }

    if (!col.groupBy) {
      let filter_type = "text";
      if (DATE_FILTER_FIELDS.includes(col.name)) {
        filter_type = "date";
      }

      filter = {
        column_id: col.id,
        ...registryIdentity,
        filter_config: {
          filter_type: filter_type,
          filter_op: "equals",
          filter_value: value,
        },
        _meta: {
          parentProperty: col.id,
        },
        id: getRandomId(),
      };

      if (col.id === "node_type") {
        filter.filter_config = {
          filter_type: "text",
          filter_op: "contains",
          filter_value: [value],
        };
      }
      if (DATE_FILTER_FIELDS.includes(col.name)) {
        filter = {
          column_id: _.snakeCase(col.id),
          ...registryIdentity,
          filter_config: {
            filter_type: "datetime",
            filter_op: "equals",
            filter_value: [value],
          },
          _meta: {
            parentProperty: col.id,
          },
          id: getRandomId(),
        };
      }
    } else if (
      col?.groupBy === "Evaluation Metrics" &&
      col?.sourceField !== "reason" &&
      String(col?.outputType || "")
        .toUpperCase()
        .replace(/[/ ]/g, "_") === "PASS_FAIL"
    ) {
      // Pass/Fail is filtered by token, not score. Casing matches the value
      // picker's choices; the backend lowercases before matching.
      // Number("") and Number(null) are 0, which would apply a wrong "Failed".
      if (value === "" || value === null || value === undefined) return;
      const rate = Number(value);
      if (rate !== 0 && rate !== 100) return;
      filter = {
        column_id: col.id,
        filter_config: {
          filter_type: "text",
          filter_op: "equals",
          filter_value: rate === 100 ? "Passed" : "Failed",
        },
        _meta: {
          parentProperty: "Evaluation Metrics",
          "Evaluation Metrics": col.id,
        },
        id: getRandomId(),
      };
    } else if (
      col?.groupBy === "Evaluation Metrics" &&
      col?.sourceField !== "reason"
    ) {
      openQuickFilter({
        filterAnchor,
        value,
        filter: {
          column_id: col.id,
          ...registryIdentity,
          // Eval ids are UUIDs, so the chip has no label without this.
          display_name: col.name,
          filter_config: {
            filter_type: "number",
            filter_op: "equals",
            filter_value: [value, ""],
            col_type: "EVAL_METRIC",
          },
          _meta: {
            parentProperty: "Evaluation Metrics",
            "Evaluation Metrics": col.id,
          },
          id: getRandomId(),
        },
      });
    } else if (col?.groupBy === "Annotation Metrics") {
      filter = {
        column_id: col.id,
        ...registryIdentity,
        // Annotation ids are UUIDs, so both the chip and the number popover
        // have nothing to show without this. On the base filter rather than the
        // NUMERIC branch so every label type gets it.
        display_name: col.name,
        _meta: {
          parentProperty: "Annotation Metrics",
          "Annotation Metrics": col.id,
        },
        id: getRandomId(),
      };
      switch (col.annotationLabelType) {
        case AnnotationLabelTypes.STAR: {
          filter = {
            ...filter,
            filter_config: {
              filter_type: "number",
              filter_op: "equals",
              filter_value: [value, ""],
            },
          };
          break;
        }
        case AnnotationLabelTypes.TEXT: {
          filter = {
            ...filter,
            filter_config: {
              filter_type: "text",
              filter_op: "equals",
              filter_value: value,
            },
          };
          break;
        }
        case AnnotationLabelTypes.THUMBS_UP_DOWN: {
          filter = {
            ...filter,
            filter_config: {
              filter_type: "boolean",
              filter_op: "equals",
              filter_value: value === "up" ? true : false,
            },
          };
          break;
        }
        case AnnotationLabelTypes.CATEGORICAL: {
          filter = {
            ...filter,
            filter_config: {
              filter_type: "text",
              filter_op: "contains",
              filter_value: value,
            },
          };
          break;
        }
        case AnnotationLabelTypes.NUMERIC: {
          openQuickFilter({
            filterAnchor,
            value,
            filter: {
              ...filter,
              filter_config: {
                filter_type: "number",
                filter_op: "equals",
                filter_value: [value, ""],
                col_type: "ANNOTATION",
              },
            },
          });
          return;
        }
      }
    }

    if (filter) {
      // Quick filters skip the toolbar normalization, so attach the col_type
      // the backend needs — without it the list 400s on a NORMAL col_type.
      let field = filter.column_id;
      // Eval and annotation ids are both UUIDs, so the chip has no readable
      // label without this.
      let fieldName =
        col?.groupBy === "Evaluation Metrics" ||
        col?.groupBy === "Annotation Metrics"
          ? col?.name
          : undefined;
      const apiColType =
        col?.groupBy === "Annotation Metrics"
          ? "ANNOTATION"
          : col?.groupBy === "Evaluation Metrics"
            ? "EVAL_METRIC"
            : "SYSTEM_METRIC";
      let operator = filter.filter_config?.filter_op;
      let value = filter.filter_config?.filter_value;

      // Trace Name's column id is `trace_name`, but the backend canonical
      // field is `name`. Remap to the wire shape the panel sends.
      if (field === "trace_name") {
        field = "name";
        fieldName = "Trace Name";
        operator = "in";
        value = Array.isArray(value) ? value : [value];
      }

      const extraFilter = buildApiFilterFromPanelRow({
        field,
        registryId,
        fieldName,
        fieldType: filter.filter_config?.filter_type,
        apiColType,
        operator,
        value,
      });
      // Replace by column_id, matching the popover path's avoidDuplicateFilterSet.
      // Appending instead would AND two values for one column — the grid empties
      // and the chips give no clue which of the two to remove.
      setFilters((prev) => avoidDuplicateFilterSet(prev || [], extraFilter));
    }
  };

export const PROJECT_SWITCHER_LIMIT = 50;

export const useProjectSwitcherPage = (searchText, enabled) =>
  useQuery({
    queryKey: ["project-list", "switcher", searchText || ""],
    queryFn: () =>
      axios.get(endpoints.project.listProjects(), {
        params: {
          project_type: "observe",
          limit: PROJECT_SWITCHER_LIMIT,
          ...(searchText ? { name: searchText } : {}),
        },
      }),
    select: (data) => data.data?.result,
    placeholderData: keepPreviousData,
    staleTime: 1 * 60 * 1000,
    enabled,
  });

export const useProjectList = (search_text, enabled = true) => {
  const payload = {};
  const queryKey = ["project-list"];

  if (search_text?.length) {
    payload.search_text = search_text;
    queryKey.push(search_text);
  }

  return useQuery({
    queryKey,
    queryFn: () =>
      axios.get(endpoints.project.listProjects(), {
        params: {
          project_type: "observe",
          ...(search_text ? { name: search_text } : {}),
        },
      }),
    select: (data) => data.data?.result?.projects,
    staleTime: 1 * 60 * 1000,
    enabled,
  });
};

const primaryGraphDropdown = "primaryGraphDropdown";

export const createCachePrimaryFilter = (userId, projectId, value) => {
  try {
    const existing = JSON.parse(
      localStorage.getItem(primaryGraphDropdown) || "{}",
    );

    if (!existing[userId]) {
      existing[userId] = {};
    }

    existing[userId][projectId] = value;

    localStorage.setItem(primaryGraphDropdown, JSON.stringify(existing));
  } catch (error) {
    logger.error("Error saving cache primary filter:", error);
  }
};

export const getCachePrimaryFilter = (userId, projectId) => {
  try {
    const existing = JSON.parse(
      localStorage.getItem(primaryGraphDropdown) || "{}",
    );
    return existing[userId]?.[projectId] || "";
  } catch (error) {
    return "";
  }
};

const LoadingHeader = () =>
  React.createElement(Skeleton, { variant: "text", width: 100, height: 20 });

// Reserve room for the full 12px timestamp, including offsets such as
// GMT+13:45, with padding on both the AG Grid cell and the renderer.
export const TIMESTAMP_COLUMN_MIN_WIDTH = 272;

// Rows drawn before the real columns arrive keep this value, so it must match.
const loadingIoColumn = (field) => ({
  headerComponent: LoadingHeader,
  field,
  flex: 2,
  minWidth: 200,
  valueGetter: (params) =>
    getLlmCellText(field, params.data?.[field]) ?? params.data?.[field],
});

export const TRACE_DEFAULT_COLUMNS = [
  {
    headerComponent: LoadingHeader,
    field: "trace_name",
    flex: 2,
    minWidth: 250,
  },
  loadingIoColumn("input"),
  loadingIoColumn("output"),
  {
    headerComponent: LoadingHeader,
    field: "start_time",
    flex: 1,
    minWidth: TIMESTAMP_COLUMN_MIN_WIDTH,
  },
  { headerComponent: LoadingHeader, field: "status", flex: 0, minWidth: 100 },
  { headerComponent: LoadingHeader, field: "latency", flex: 0, minWidth: 120 },
  {
    headerComponent: LoadingHeader,
    field: "total_tokens",
    flex: 1,
    minWidth: 200,
  },
  { headerComponent: LoadingHeader, field: "cost", flex: 0, minWidth: 130 },
  { headerComponent: LoadingHeader, field: "model", flex: 1, minWidth: 130 },
  { headerComponent: LoadingHeader, field: "tags", flex: 1, minWidth: 150 },
  { headerComponent: LoadingHeader, field: "user_id", flex: 1, minWidth: 120 },
];

export const SPAN_DEFAULT_COLUMNS = [
  {
    headerComponent: LoadingHeader,
    field: "operation_name",
    flex: 2,
    minWidth: 250,
  },
  { headerComponent: LoadingHeader, field: "status", flex: 0, minWidth: 100 },
  {
    headerComponent: LoadingHeader,
    field: "start_time",
    flex: 1,
    minWidth: TIMESTAMP_COLUMN_MIN_WIDTH,
  },
  loadingIoColumn("input"),
  loadingIoColumn("output"),
  { headerComponent: LoadingHeader, field: "duration", flex: 0, minWidth: 120 },
  {
    headerComponent: LoadingHeader,
    field: "total_tokens",
    flex: 0,
    minWidth: 110,
  },
  { headerComponent: LoadingHeader, field: "cost", flex: 0, minWidth: 110 },
  { headerComponent: LoadingHeader, field: "model", flex: 1, minWidth: 130 },
];

// Column-specific width overrides for a polished layout
const COLUMN_SIZE_MAP = {
  trace_name: { minWidth: 250, flex: 2 },
  name: { minWidth: 250, flex: 2 },
  status: { minWidth: 130, maxWidth: 160, flex: 0 },
  issues: { minWidth: 112, maxWidth: 140, flex: 0 },
  latency: { minWidth: 100, maxWidth: 140, flex: 0 },
  latency_ms: { minWidth: 100, maxWidth: 140, flex: 0 },
  total_tokens: { minWidth: 240, flex: 1 },
  prompt_tokens: { minWidth: 100, maxWidth: 130, flex: 0 },
  completion_tokens: { minWidth: 100, maxWidth: 130, flex: 0 },
  total_cost: { minWidth: 130, flex: 0 },
  cost: { minWidth: 130, flex: 0 },
  model: { minWidth: 120, flex: 1 },
  start_time: { minWidth: TIMESTAMP_COLUMN_MIN_WIDTH, flex: 1 },
  input: { minWidth: 200, flex: 2 },
  output: { minWidth: 200, flex: 2 },
  tags: { minWidth: 150, flex: 1 },
  labels: { minWidth: 150, flex: 1 },
  user_id: { minWidth: 120, flex: 1 },
  observation_levels: { minWidth: 140, maxWidth: 200, flex: 0 },
  operation_name: { minWidth: 250, flex: 2 },
  duration: { minWidth: 100, maxWidth: 140, flex: 0 },
};

// Override display names for specific columns
const COLUMN_NAME_OVERRIDES = {
  start_time: "Timestamp",
  total_tokens: "Tokens",
  cost: "Total Cost",
  observation_levels: "Observation Levels",
};

// Keep the empty dash on the same side as a rendered eval chip.
export const OBSERVE_EVAL_CELL_STYLE = {
  display: "flex",
  alignItems: "center",
  height: "100%",
  justifyContent: "flex-start",
};

export const getTraceListColumnDefs = (col) => {
  const colId = col?.id;
  const isInputOutput = colId === "input" || colId === "output";
  const isCustomColumn = col?.groupBy === "Custom Columns";
  const isReasonColumn = col?.sourceField === "reason";
  const sizeOverrides = COLUMN_SIZE_MAP[colId] || {};

  // Eval, annotation, and custom columns need wider minWidth for readable names.
  // Reason columns are text-heavy so default to an even wider min width.
  const isEvalOrAnnotation =
    col?.groupBy === "Evaluation Metrics" ||
    col?.groupBy === "Annotation Metrics";
  const defaultMinWidth = isReasonColumn
    ? 240
    : isCustomColumn
      ? 180
      : col?.groupBy === "Evaluation Metrics"
        ? evalColumnMinWidth(col, 150)
        : isEvalOrAnnotation
          ? 150
          : 80;

  // Custom columns need a valueGetter that handles dot-notation keys
  // and extracts values from flat row data (attributes included by backend).
  const getCustomValueGetter = () => {
    return {
      valueGetter: (params) => {
        if (!params.data) return null;
        let value = params.data[colId];
        // Try dot-notation traversal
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
  };

  return {
    headerName: COLUMN_NAME_OVERRIDES[colId] || col.name,
    ...(isCustomColumn ? { colId: col.id } : { field: col.id }),
    hide: !col?.isVisible,
    context: { sourceColumn: col },
    minWidth: defaultMinWidth,
    flex: 1,
    resizable: true,
    ...sizeOverrides,
    headerComponent: CustomTraceHeaderRenderer,
    headerComponentParams: {
      group: col?.groupBy,
    },
    // Use valueGetter for input/output columns to normalize objects to strings
    // This prevents flickering when polling because AG Grid compares normalized strings
    // instead of object references
    ...(isCustomColumn
      ? getCustomValueGetter()
      : isInputOutput
        ? {
            valueGetter: (params) => {
              const value = params.data?.[colId];
              if (isCellValueEmpty(value)) {
                return null;
              }
              const llmText = getLlmCellText(colId, value);
              if (llmText) return llmText;
              // Normalize objects to JSON strings for stable comparison
              if (typeof value === "object") {
                return JSON.stringify(value);
              }
              return value;
            },
          }
        : {}),
    cellStyle: (params) => {
      if (col?.groupBy === "Evaluation Metrics" && !isReasonColumn) {
        return OBSERVE_EVAL_CELL_STYLE;
      }
      const value = params.value;
      // The tags column keeps its default left alignment so an empty "+ Tag"
      // sits where the chips will, instead of jumping from center to left.
      const cellColId = params?.colDef?.context?.sourceColumn?.id;
      if (isCellValueEmpty(value) && cellColId !== "tags") {
        return {
          display: "flex",
          height: "100%",
          justifyContent: "center",
        };
      }
    },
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
        return { component: IPOPCell, params: { subject: "trace" } };
      }
      // A qualified null cost means unknown pricing, not an empty cell. Keep
      // its observed-only explanation reachable through the actual grid path.
      // The same holds when the list reports the price as unknown apart from
      // the amount (cost_status / price_known): CostCell shows "Unknown".
      if (
        RENDERER_CONFIG.costColumns.includes(colId) &&
        (params.data?._captureCoverage?.coverage_unknown ||
          params.data?.cost_status === "unknown" ||
          params.data?.price_known === false)
      ) {
        return { component: CustomTraceRenderer };
      }
      // The tags column stays interactive even when empty so a first tag can
      // be added via its "+ Tag" affordance. Other columns render nothing when
      // empty (valueFormatter shows "-").
      if (isCellValueEmpty(value) && colId !== "tags") {
        return null;
      }

      if (RENDERER_CONFIG.nameColumns.includes(colId)) {
        return {
          component: NameCell,
        };
      }
      if (colId === "input" || colId === "output") {
        return {
          component: IPOPCell,
          params: { subject: "trace" },
        };
      }
      // Use CustomTraceRenderer for non-empty values
      return { component: CustomTraceRenderer };
    },
    // Add tooltip for input/output and custom columns — both can contain
    // long text or JSON payloads that overflow the cell; tooltip lets the
    // user read the full value on hover.
    ...(col?.id === "input" || col?.id === "output" || isCustomColumn
      ? {
          tooltipComponent: IPOPTooltipComponent,
          tooltipComponentParams: { subject: "trace" },
          tooltipValueGetter: (params) => {
            // Never hand a content_unavailable side's preview to the tooltip.
            // The non-empty value also keeps the tooltip opening when that
            // preview is empty.
            if (isInputOutput && isSideUnavailable(params.data, colId)) {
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

// A trace-list cell is an aggregate object ({score}, {thumbs_up, thumbs_down}
// or {choice: count}) next to an `annotators` map. A span-list cell is the
// bare value of one score: a number, a thumbs boolean, a text string or the
// list of chosen options. Read either into what NewAnnotationCellRenderer
// draws; 0 and false are real scores, not empty cells.
const annotationCellValue = (metricData) => {
  if (metricData === null || metricData === undefined || metricData === "") {
    return null;
  }
  if (typeof metricData === "boolean") return metricData ? "up" : "down";
  if (Array.isArray(metricData)) {
    return metricData.length > 0
      ? Object.fromEntries(metricData.map((choice) => [choice, 1]))
      : null;
  }
  if (typeof metricData !== "object") return metricData;
  if (metricData.score !== undefined) return metricData.score;
  const { annotators: _, ...aggregates } = metricData;
  return Object.keys(aggregates).length > 0 ? aggregates : null;
};

// `perAnnotator: false` is for rows that hold one value per label with no
// per-annotator breakdown (the span list): each label gets a single column
// that reads that value, since per-annotator sub-columns could only be empty.
export const generateAnnotationColumnsForTracing = (
  items = [],
  expandedMetrics = [],
  { perAnnotator = true } = {},
) => {
  if (!items.length) {
    return [];
  }

  const grouping = {};
  for (const eachCol of items) {
    if (!grouping[eachCol?.groupBy]) {
      grouping[eachCol?.groupBy] = [eachCol];
    } else {
      grouping[eachCol?.groupBy].push(eachCol);
    }
  }

  return Object.values(grouping).flatMap((metrics) =>
    metrics.flatMap((metric) => {
      const metricId = metric?.id;
      const displayName = metric?.name?.replace(/_/g, " ") || metricId;
      const outputType = metric?.annotationLabelType;
      const settings = metric?.settings || {};
      const answerCount = (data) => data?.[metricId]?.count;
      const isExpanded =
        outputType === "text" || expandedMetrics.includes(metricId);

      if (!isExpanded) {
        return {
          headerName: displayName,
          field: metricId,
          flex: 1,
          minWidth: 200,
          headerComponent: AnnotationHeaderCellRenderer,
          headerComponentParams: {
            displayName: displayName,
            metricId,
            isTextType: outputType === "text",
            showActions: true,
          },
          valueGetter: (params) =>
            annotationCellValue(params?.data?.[metricId]),
          cellRenderer: NewAnnotationCellRenderer,
          cellRendererParams: {
            annotationType: outputType,
            isAverage: true,
            answerCount,
            settings,
            originType: "Tracing",
          },
        };
      }

      // Expanded columns stay flat so AG Grid does not create a tall global
      // grouped-header row that makes unrelated columns look oversized.
      const metricAnnotators = perAnnotator
        ? Object.values(metric?.annotators || {})
        : [];

      const avgColumn = {
        headerName: "Avg",
        field: `${metricId}.score`,
        flex: 1,
        minWidth: 200,
        headerComponent: AnnotationHeaderCellRenderer,
        headerComponentParams: {
          displayName,
          metricId,
          isTextType: false,
          subLabel: "Avg",
          subLabelType: "average",
          showActions: true,
        },
        valueGetter: (params) => annotationCellValue(params?.data?.[metricId]),
        cellRenderer: NewAnnotationCellRenderer,
        cellRendererParams: {
          annotationType: outputType,
          isAverage: true,
          answerCount,
          settings,
          originType: "Tracing",
        },
      };

      const annotatorColumns = metricAnnotators.map((annotator) => ({
        headerName: annotator?.user_name,
        field: `${metricId}.annotators.${annotator?.user_id}`,
        flex: 1,
        minWidth: 200,
        ...(outputType === "text" ? { wrapText: true, autoHeight: true } : {}),
        headerComponent: AnnotationHeaderCellRenderer,
        headerComponentParams: {
          displayName,
          metricId,
          isTextType: outputType === "text",
          subLabel: annotator?.user_name,
          subLabelType: "person",
          showActions: outputType === "text",
        },
        valueGetter: (params) => {
          const annotatorData =
            params?.data?.[metricId]?.annotators?.[annotator.user_id];
          if (!annotatorData) return null;
          if (annotatorData?.score !== undefined) return annotatorData?.score;

          return annotatorData.value ?? null;
        },
        cellRenderer: NewAnnotationCellRenderer,
        cellRendererParams: {
          annotationType: outputType,
          isAverage: false,
          settings,
          originType: "Tracing",
        },
      }));

      if (outputType === "text" && metricAnnotators.length === 0) {
        return [
          {
            headerName: displayName,
            field: metricId,
            flex: 1,
            minWidth: 200,
            wrapText: true,
            autoHeight: true,
            headerComponent: AnnotationHeaderCellRenderer,
            headerComponentParams: {
              displayName,
              metricId,
              isTextType: true,
              showActions: false,
            },
            // No column has a person's name here, so an answer that names
            // nobody (an end user's) stands in this one.
            valueGetter: (params) => {
              const cell = params?.data?.[metricId];
              return (
                annotationCellValue(cell) ??
                cell?.annotators?.None?.value ??
                null
              );
            },
            cellRenderer: NewAnnotationCellRenderer,
            cellRendererParams: {
              annotationType: outputType,
              isAverage: false,
              settings,
              originType: "Tracing",
            },
          },
        ];
      }

      return [
        ...(outputType !== "text" ? [avgColumn] : []),
        ...annotatorColumns,
      ];
    }),
  );
};

export const DOC_LINKS = {
  llmTracing: "https://docs.futureagi.com/docs/observe",
  sessions: "https://docs.futureagi.com/docs/observe/features/session",
  evals: "https://docs.futureagi.com/docs/observe/features/evals",
  alerts: "https://docs.futureagi.com/docs/observe/features/alerts",
  users:
    "https://docs.futureagi.com/docs/observe/features/manual-tracing/set-session-user-id",
  charts: "https://docs.futureagi.com/docs/observe/features/evals",
};

export const LLM_TABS = {
  TRACE: "trace",
  SPAN: "spans",
};

export const FILTER_FOR_HAS_EVAL = {
  column_id: "has_eval",
  filter_config: {
    filter_type: "boolean",
    filter_op: "equals",
    filter_value: true,
  },
};

// Strip UI-only keys per UI_FILTER_ITEM_KEYS in src/api/contracts/filter-contract.js.
export const toBackendFilters = (filters) =>
  (filters || []).map(({ id, registryId, _meta, col_type, ...rest }) => ({
    ...rest,
    ...(registryId && !rest.property_id ? { property_id: registryId } : {}),
  }));

// Filter rows carried by a link into the observe list. They seed extraFilters
// rather than the primaryTraceFilter URL state because extraFilters is what the
// filter panel renders — a scope arriving through this channel is visible and
// removable, not silently applied.
export const OBSERVE_LINK_FILTER_PARAM = "observeLinkFilter";

export const FILTER_FOR_ERRORS = {
  column_id: "status",
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value: "ERROR",
  },
};

export const FILTER_FOR_NON_ANNOTATED = {
  column_id: "has_annotation",
  filter_config: {
    filter_type: "boolean",
    filter_op: "equals",
    filter_value: false,
  },
};
