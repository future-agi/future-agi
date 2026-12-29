import { endOfToday, sub } from "date-fns";
import { tokenToPreset } from "src/sections/projects/timeWindowPresets";
import { inferPresetForLegacy } from "src/sections/projects/legacyPresetInference";
import EvalsAndTasksCustomTooltip from "./Renderers/EvalsAndTasksCustomToolTip";
import FilterChipsRenderer from "./Renderers/FilterChipsRenderer";
import RunningStatusRenderer from "./Renderers/RunningStatusRenderer";
import _ from "lodash";
import { dateValueFormatter } from "src/utils/dateTimeUtils";
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { formatDate } from "src/utils/report-utils";
import { canonicalEntries } from "src/utils/utils";
import { NULL_OPERATORS } from "src/components/ComplexFilter/common";
import { hydrateStoredFilterList } from "src/api/contracts/filter-contract";
import { ID_ONLY_FIELDS } from "src/sections/projects/LLMTracing/idFields";
import { readEvalTaskDetail } from "./task_detail_read";
import { conditionToForm } from "./task_webhook";
import {
  DATASET_SOURCE_FILTER_KEYS,
  extractTaskDatasetSource,
} from "src/sections/tasks/datasetSourceApi";

// Operator categories shared by the task filter wire builders (validation.js,
// TaskLivePreview) and TaskFilterBar.
export const RANGE_OPS = new Set(["between", "not_between"]);
export const LIST_OPS = new Set(["in", "not_in"]);
export const NO_VALUE_OPS = new Set(NULL_OPERATORS);

export const getEvalsTaskColumnConfig = (observeId) => {
  const columns = [
    {
      headerName: "Task Name",
      field: "name",
      minWidth: 200,
      headerClass: "custom-header-text",
    },
    {
      headerName: "Filters Applied",
      field: "filters_applied",
      sortable: false,
      filter: false,
      headerClass: "custom-header-text",
      minWidth: 300,
      cellRenderer: FilterChipsRenderer,
      tooltipValueGetter: (params) => {
        const filters = params.value || [];
        return filters.join(", ");
      },
      tooltipComponent: EvalsAndTasksCustomTooltip,
      valueGetter: (params) => {
        const filters = [];
        const observation_types =
          params?.data?.filters_applied?.observation_type ?? [];
        if (observation_types?.length > 0) {
          filters.push(
            `Span Type is ${_.toUpper(params?.data?.filters_applied?.observation_type)}`,
          );
        }

        const scope = params?.data?.filters_applied;
        const spanAttributes = [
          ...(scope?.filters || []),
          ...(scope?.span_attributes_filters || []),
        ];

        if (spanAttributes.length > 0) {
          const customAttributeString = `Custom attribute is ${spanAttributes
            .map((f) => `(${f.column_id})`)
            .join(",")}`;

          filters.push(customAttributeString);
        }
        return filters;
      },
    },
    {
      headerName: "Evals Applied",
      headerClass: "custom-header-text",
      field: "evals_applied",
      sortable: false,
      filter: false,
      minWidth: 300,
      cellRenderer: FilterChipsRenderer,
      tooltipValueGetter: (params) => {
        const filters = params?.data?.evals_applied || [];
        return filters.join(", ");
      },
      tooltipComponent: EvalsAndTasksCustomTooltip,
    },
    {
      headerName: "Sampling Rate",
      field: "sampling_rate",
      headerClass: "custom-header-text",
      minWidth: 200,
      valueFormatter: (params) => {
        return `${params.value}%`;
      },
    },
    {
      headerName: "Date Created",
      field: "created_at",
      headerClass: "custom-header-text",
      minWidth: 200,
      valueFormatter: dateValueFormatter,
    },
    {
      headerName: "Run Status",
      headerClass: "custom-header-text",
      field: "status",
      minWidth: 200,
      cellRenderer: RunningStatusRenderer,
    },
    {
      headerName: "Last Run",
      headerClass: "custom-header-text",
      field: "last_run",
      minWidth: 200,
      valueFormatter: dateValueFormatter,
    },
  ];

  if (!observeId) {
    columns.splice(1, 0, {
      headerName: "Project Name",
      headerClass: "custom-header-text",
      field: "project_name",
      minWidth: 200,
    });
  }

  return columns;
};

export const EvalTaskFilterDefinition = (observeId) => {
  const filters = [
    {
      propertyName: "Task Name",
      propertyId: "name",
      filterType: { type: "text" },
      defaultFilter: "contains",
    },
    {
      propertyName: "Sampling Rate",
      propertyId: "sampling_rate",
      filterType: { type: "number" },
    },
    {
      propertyName: "Date Created",
      propertyId: "created_at",
      filterType: { type: "date" },
    },
    {
      propertyName: "Run Status",
      propertyId: "status",
      filterType: {
        type: "option",
        options: [
          {
            value: "running",
            label: "Running",
          },
          {
            value: "completed",
            label: "Completed",
          },
          {
            value: "failed",
            label: "Failed",
          },
          {
            value: "pending",
            label: "Pending",
          },
          {
            value: "paused",
            label: "Paused",
          },
        ],
      },
    },
    {
      propertyName: "Last Run",
      propertyId: "lastRun",
      filterType: { type: "date" },
    },
  ];

  if (!observeId) {
    filters.splice(1, 0, {
      propertyName: "Project Name",
      propertyId: "projectName",
      filterType: { type: "text" },
      defaultFilter: "contains",
    });
  }

  return filters;
};

// TraceFilterPanel `fieldCategory` → BE col_type enum. Fallback only —
// the row's `apiColType` (set by TraceFilterPanel via metricToTraceFilterProperty)
// is the source of truth when present.
export const FIELD_CATEGORY_TO_COL_TYPE = {
  attribute: "SPAN_ATTRIBUTE",
  system: "SYSTEM_METRIC",
  eval: "EVAL_METRIC",
  annotation: "ANNOTATION",
};

// Legacy annotation controls without an explicit source use these column ids.
// A customer attribute may share either name; explicit source identity wins.
export const ANNOTATION_COLUMN_IDS = new Set(["annotator", "my_annotations"]);

// Reserved metadata keys on the saved BE filters dict — every other key
// becomes a generic system filter row.
const RESERVED_FILTER_KEYS = new Set([
  "project_id",
  "date_range",
  "date_preset",
  "start_date",
  "end_date",
  "filters",
  "span_attributes_filters",
  // A dataset-source task's scope, not trace filters.
  ...DATASET_SOURCE_FILTER_KEYS,
]);

// Legacy → current vocabulary aliases for the system-filter hydration path.
const FILTER_KEY_ALIAS = {
  observation_type: "span_kind",
};

export const formatTaskFilters = (
  filters_applied,
  preserveEnvelope = false,
) => {
  if (!filters_applied) return [];

  // The backend ANDs these lists; neither is an alias for the other.
  const span_attributes_filters = [
    "filters",
    "span_attributes_filters",
  ].flatMap((list) =>
    (Array.isArray(filters_applied[list]) ? filters_applied[list] : []).flatMap(
      (raw, index) =>
        hydrateStoredFilterList([raw]).map((i) => ({
          ...(preserveEnvelope
            ? { storedFilterList: list, storedFilterIndex: index }
            : {}),
          property: "attributes",
          propertyId: i?.column_id,
          ...(i?.property_id ? { registryId: i.property_id } : {}),
          // Hydration's generic attributes sentinel must not retype legacy controls.
          apiColType:
            i?.filter_config?.col_type ||
            (ANNOTATION_COLUMN_IDS.has(i?.column_id)
              ? "ANNOTATION"
              : ID_ONLY_FIELDS.has(i?.column_id) ||
                  i?.column_id === "session_id"
                ? "SYSTEM_METRIC"
                : undefined),
          filterConfig: {
            filterType: i?.filter_config?.filter_type,
            filterOp: i?.filter_config?.filter_op,
            filterValue: i?.filter_config?.filter_value,
            colType: i?.filter_config?.col_type,
            attributeValueTypes: i?.filter_config?.attribute_value_types,
          },
        })),
    ),
  );

  // Every other top-level key → one generic system-filter row per value.
  // canonicalEntries skips the camelCase aliases the axios interceptor adds
  // (avoids duplicate chips + correctly filters reserved keys).
  const systemFilters = [];
  canonicalEntries(filters_applied).forEach(([key, vals]) => {
    if (RESERVED_FILTER_KEYS.has(key)) return;
    const field = FILTER_KEY_ALIAS[key] || key;
    const arr = Array.isArray(vals) ? vals : [vals];
    arr.forEach((v) => {
      if (v === undefined || v === null || v === "") return;
      systemFilters.push({
        property: field,
        filterConfig: {
          filterType: typeof v === "number" ? "number" : "text",
          filterOp: "equals",
          filterValue: v,
        },
      });
    });
  });

  return [...systemFilters, ...span_attributes_filters];
};

export const getDefaultTaskValues = (data, observeId) => {
  if (data) {
    const values = {
      name: data?.name,
      project: data?.project_id,
      filters: formatTaskFilters(
        data.filters_applied,
        Boolean(data.sampling_policy),
      ),
      ...(data.sampling_policy && {
        storedFilterEnvelope: data.filters_applied || {},
      }),
      spansLimit: Number(data?.spans_limit),
      samplingRate: Number(data?.sampling_rate),
      samplingPolicy: data?.sampling_policy ?? null,
      evalsDetails: data?.evals_applied,
      runType: data?.run_type,
      rowType: data?.row_type ?? "spans",
      startDate: formatDate(
        sub(new Date(), {
          months: 6,
        }),
      ),
      endDate: formatDate(endOfToday()),
      // Null is "never set": such a field is left out of the next save.
      weekly_spend_limit_usd:
        data?.weekly_spend_limit_usd == null
          ? null
          : Number(data.weekly_spend_limit_usd),
      run_condition: conditionToForm(data?.run_condition),
      run_condition_saved: Boolean(data?.run_condition),
      // The saved address is never read back, only whether there is one.
      webhook_saved: Boolean(data?.webhook_configured),
      webhook_condition: conditionToForm(data?.webhook_condition),
      webhook_signing_secret: data?.webhook_signing_secret ?? null,
      webhook_url: null,
      webhook_replace: false,
      webhook_clear: false,
    };

    if (data?.run_type != "continuous") {
      const savedRange = data?.filters_applied?.date_range;
      if (Array.isArray(savedRange) && savedRange.length === 2) {
        values.savedHistoricalWindow = [...savedRange];
        values.savedDatePreset = data?.filters_applied?.date_preset;
      }
      const startDateValue =
        data?.filters_applied?.start_date ||
        data?.filters_applied?.date_range?.[0];
      const endDateValue =
        data?.filters_applied?.end_date ||
        data?.filters_applied?.date_range?.[1];

      if (startDateValue) {
        values.startDate = formatDate(new Date(startDateValue));
      }
      if (endDateValue) {
        values.endDate = formatDate(new Date(endDateValue));
      }
    }

    // A dataset-source task opens in the Dataset source mode it was made in.
    const datasetSource = extractTaskDatasetSource(data);
    if (datasetSource) {
      values.sourceType = "dataset";
      values.datasetId = datasetSource.datasetId;
      values.datasetName = datasetSource.datasetName;
      values.datasetVersionId = datasetSource.datasetVersionId;
      values.rowIds = datasetSource.rowIds;
      values.columnMapping = datasetSource.columnMapping;
    }

    // Without a stored key the task predates the field, so infer.
    const storedPreset = tokenToPreset(data?.filters_applied?.date_preset);
    values.datePreset =
      storedPreset || inferPresetForLegacy(values.startDate, values.endDate);

    return values;
  } else {
    return {
      name: "",
      project: observeId ? observeId : "",
      filters: [],
      spansLimit: "",
      samplingRate: 100,
      evalsDetails: [],
      rowType: "spans",
      startDate: formatDate(
        sub(new Date(), {
          months: 6,
        }),
      ),
      endDate: formatDate(endOfToday()),
      datePreset: "6M",
      runType: "",
    };
  }
};

export const useGetTaskData = (taskId, options) => {
  const configuredRefetchInterval = options?.refetchInterval;

  return useQuery({
    ...options,
    queryKey: ["taskDetails", taskId],
    queryFn: ({ signal }) =>
      readEvalTaskDetail(
        ({ signal: requestSignal, timeout }) =>
          axios.get(endpoints.project.getEvalTaskDetails(taskId), {
            signal: requestSignal,
            timeout,
          }),
        signal,
      ),
    select: (d) => d?.data?.result,
    retry: false,
    refetchInterval: configuredRefetchInterval
      ? (query) => {
          if (query?.state?.status === "error") return false;
          return typeof configuredRefetchInterval === "function"
            ? configuredRefetchInterval(query)
            : configuredRefetchInterval;
        }
      : false,
  });
};
