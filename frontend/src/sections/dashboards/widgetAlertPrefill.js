import { paths } from "src/routes/paths";
import { AllowedEvalSpanTypes } from "src/utils/constant";
import { isUUID } from "src/utils/utils";
import { TRACE_METRIC_SOURCES } from "./widgetUtils";

const KNOWN_SPAN_TYPES = new Set(
  AllowedEvalSpanTypes.map((t) => String(t.value).toLowerCase()),
);

const INCLUDE_OPS = new Set(["equals", "eq", "in", "is"]);
const UNARY_OP_MAP = Object.freeze({
  is_null: "is_null",
  is_not_null: "is_not_null",
  is_set: "is_not_null",
  exists: "is_not_null",
  is_not_set: "is_null",
  not_exists: "is_null",
});

const TOKEN_SUBSET_METRICS = new Set([
  "prompt_tokens",
  "completion_tokens",
  "input_tokens",
  "output_tokens",
]);

const SYSTEM_METRIC_TO_ALERT_TYPE = Object.freeze({
  latency: "span_response_time",
  duration: "span_response_time",
  span_latency: "span_response_time",
  span_response_time: "span_response_time",
  response_time: "span_response_time",
  llm_latency: "llm_response_time",
  llm_response_time: "llm_response_time",
  llm_duration: "llm_response_time",
  error_count: "count_of_errors",
  errors: "count_of_errors",
  count_of_errors: "count_of_errors",
  error_rate: "llm_api_failure_rates",
  llm_error_rate: "llm_api_failure_rates",
  llm_api_failure_rates: "llm_api_failure_rates",
  failure_rate: "llm_api_failure_rates",
  function_calling_error_rate: "error_rates_for_function_calling",
  tool_error_rate: "error_rates_for_function_calling",
  error_rates_for_function_calling: "error_rates_for_function_calling",
  error_free_session_rate: "error_free_session_rates",
  error_free_session_rates: "error_free_session_rates",
  service_provider_error_rate: "service_provider_error_rates",
  service_provider_error_rates: "service_provider_error_rates",
  provider_error_rate: "service_provider_error_rates",
  cost: "daily_cost",
  total_cost: "daily_cost",
  daily_cost: "daily_cost",
  llm_cost: "daily_cost",
  tokens: "token_usage",
  total_tokens: "token_usage",
  token_count: "token_usage",
  token_usage: "token_usage",
  prompt_tokens: "token_usage",
  completion_tokens: "token_usage",
  input_tokens: "token_usage",
  output_tokens: "token_usage",
  daily_tokens_spent: "daily_tokens_spent",
  monthly_tokens_spent: "monthly_tokens_spent",
});

const OBSERVATION_TYPE_COLUMNS = new Set([
  "observation_type",
  "observationtype",
  "span_kind",
  "span.kind",
]);

export const MAX_PREFILL_NOTICES = 8;

export function canCreateAlertFromWidget(widget) {
  return Boolean(widget && widget.query_config?.source !== "sql");
}

export function mapWidgetMetricToAlertPrefill(metric) {
  if (!metric || typeof metric !== "object") {
    return { metricType: "", metric: "", notices: [] };
  }

  const notices = [];
  const source = String(metric.source || "")
    .trim()
    .toLowerCase();
  if (source && !TRACE_METRIC_SOURCES.has(source)) {
    notices.push(
      `Widget source (${source}) is not supported by trace alerts; choose a metric manually.`,
    );
    return { metricType: "", metric: "", notices };
  }

  const rawType = String(metric.type || metric.category || "")
    .trim()
    .toLowerCase();
  const agg = String(metric.aggregation || "")
    .trim()
    .toLowerCase();
  const displayLabel = String(
    metric.display_name || metric.displayName || metric.name || metric.id || "",
  ).trim();

  if (rawType === "eval_metric" || rawType === "evalmetric") {
    const evalId = typeof metric.id === "string" ? metric.id.trim() : "";
    if (!isUUID(evalId)) {
      notices.push(
        "The widget's evaluation could not be carried over; choose a metric below.",
      );
      return { metricType: "evaluation_metrics", metric: "", notices };
    }
    return {
      metricType: "evaluation_metrics",
      metric: evalId,
      notices,
    };
  }

  if (rawType === "annotation_metric" || rawType === "annotationmetric") {
    notices.push(
      displayLabel
        ? `Select the feedback label (${displayLabel}) to finish configuring this feedback score alert.`
        : "Select a feedback label to finish configuring this feedback score alert.",
    );
    return {
      metricType: "annotation_score",
      metric: "",
      notices,
    };
  }

  const candidates = [metric.id, metric.name];
  for (const candidate of candidates) {
    if (typeof candidate !== "string") continue;
    const normalized = candidate.trim().toLowerCase();
    const mapped = SYSTEM_METRIC_TO_ALERT_TYPE[normalized];
    if (!mapped) continue;

    if (
      (mapped === "span_response_time" || mapped === "llm_response_time") &&
      agg &&
      agg !== "avg"
    ) {
      notices.push(
        `Aggregation (${agg}) is not carried over; response time alerts use average latency.`,
      );
    }
    if (TOKEN_SUBSET_METRICS.has(normalized)) {
      notices.push(
        `${displayLabel || normalized} was mapped to total token usage (sum of all tokens).`,
      );
    } else if (mapped === "token_usage" && agg && agg !== "sum") {
      notices.push(
        `Aggregation (${agg}) is not carried over; token usage alerts sum tokens over the window.`,
      );
    }
    if (normalized === "error_rate" || normalized === "failure_rate") {
      notices.push(
        "Error rate was mapped to LLM API failure rate (0-1 ratio over LLM spans).",
      );
    }
    if (mapped === "daily_cost" && agg && agg !== "sum") {
      notices.push(
        `Aggregation (${agg}) is not carried over; daily cost alerts sum cost over the window.`,
      );
    }
    return {
      metricType: mapped,
      metric: "",
      notices,
    };
  }

  if (displayLabel) {
    notices.push(
      `Metric (${displayLabel}) does not map directly to an alert type; choose a metric below.`,
    );
  }
  return { metricType: "", metric: "", notices };
}

export function extractWidgetAlertProject(widget, dashboard) {
  const queryConfig = widget?.query_config;
  const projectIds = Array.isArray(queryConfig?.project_ids)
    ? queryConfig.project_ids.filter(Boolean)
    : [];
  if (projectIds.length === 1) {
    return String(projectIds[0]).trim();
  }
  if (projectIds.length > 1) {
    return "";
  }
  const singleProject = queryConfig?.project_id || dashboard?.project_id || "";
  return singleProject ? String(singleProject).trim() : "";
}

function unwrapFilter(raw) {
  if (!raw || typeof raw !== "object") return null;
  if (!raw.filter_config && raw.canonical_filter?.filter_config) {
    return raw.canonical_filter;
  }
  return raw;
}

export function extractWidgetAlertFilters(widget) {
  const queryConfig = widget?.query_config;
  const primaryMetric = Array.isArray(queryConfig?.metrics)
    ? queryConfig.metrics[0]
    : null;
  const rawFilters = [
    ...(Array.isArray(queryConfig?.filters) ? queryConfig.filters : []),
    ...(Array.isArray(primaryMetric?.filters) ? primaryMetric.filters : []),
  ];

  const observationTypes = [];
  const seenObservationTypes = new Set();
  const spanAttributesFilters = [];
  const seenSpanAttrs = new Set();
  const droppedFilters = [];

  for (const item of rawFilters) {
    const filter = unwrapFilter(item);
    if (!filter) continue;
    const config = filter.filter_config || filter.filterConfig || {};
    const columnId = String(
      filter.column_id || filter.columnId || filter.metric_name || filter.id || "",
    ).trim();
    if (!columnId) continue;

    const filterLabel = String(
      filter.display_name || filter.displayName || columnId,
    ).trim();
    const normalizedCol = columnId.toLowerCase();
    const filterValue =
      "filter_value" in config ? config.filter_value : config.filterValue;
    const rawOp = String(config.filter_op || config.filterOp || "equals")
      .trim()
      .toLowerCase();
    const filterType = config.filter_type || config.filterType || "text";
    const colType = String(config.col_type || config.colType || "")
      .trim()
      .toUpperCase();

    if (OBSERVATION_TYPE_COLUMNS.has(normalizedCol)) {
      if (!INCLUDE_OPS.has(rawOp)) {
        droppedFilters.push(`${filterLabel} (${rawOp})`);
        continue;
      }
      const values = Array.isArray(filterValue) ? filterValue : [filterValue];
      let carriedAny = false;
      for (const value of values) {
        const str = value == null ? "" : String(value).trim().toLowerCase();
        if (str && KNOWN_SPAN_TYPES.has(str)) {
          carriedAny = true;
          if (!seenObservationTypes.has(str)) {
            seenObservationTypes.add(str);
            observationTypes.push(str);
          }
        }
      }
      if (!carriedAny) {
        droppedFilters.push(filterLabel);
      }
      continue;
    }

    if (
      colType === "SPAN_ATTRIBUTE" ||
      String(filter.type || "").toLowerCase() === "custom_attribute"
    ) {
      const mappedUnaryOp = UNARY_OP_MAP[rawOp];
      const hasValue =
        filterValue !== undefined &&
        filterValue !== null &&
        String(filterValue).trim() !== "";
      if (!mappedUnaryOp && !hasValue) {
        droppedFilters.push(filterLabel);
        continue;
      }
      const entry = {
        column_id: columnId,
        filter_config: {
          filter_type: filterType,
          filter_op: mappedUnaryOp || rawOp,
          filter_value: mappedUnaryOp ? "" : filterValue,
          col_type: "SPAN_ATTRIBUTE",
        },
      };
      const key = JSON.stringify(entry);
      if (!seenSpanAttrs.has(key)) {
        seenSpanAttrs.add(key);
        spanAttributesFilters.push(entry);
      }
      continue;
    }

    droppedFilters.push(filterLabel);
  }

  const filters =
    observationTypes.length > 0 || spanAttributesFilters.length > 0
      ? {
          ...(observationTypes.length > 0 && {
            observation_type: observationTypes,
          }),
          ...(spanAttributesFilters.length > 0 && {
            span_attributes_filters: spanAttributesFilters,
          }),
        }
      : null;

  return { filters, droppedFilters };
}

export function buildWidgetAlertCreateUrl(widget, dashboard) {
  const params = new URLSearchParams({ create: "1" });
  const metrics = Array.isArray(widget?.query_config?.metrics)
    ? widget.query_config.metrics
    : [];
  const primaryMetric = metrics[0] || null;
  const {
    metricType,
    metric,
    notices: metricNotices,
  } = mapWidgetMetricToAlertPrefill(primaryMetric);

  const notices = [...metricNotices];

  if (metrics.length > 1) {
    const primaryLabel = String(
      primaryMetric?.display_name ||
        primaryMetric?.displayName ||
        primaryMetric?.name ||
        primaryMetric?.id ||
        "first metric",
    ).trim();
    notices.push(
      `Only the first metric (${primaryLabel}) was pre-filled; ${metrics.length - 1} other metric(s) were not carried over.`,
    );
  }

  const breakdowns = Array.isArray(widget?.query_config?.breakdowns)
    ? widget.query_config.breakdowns.filter(Boolean)
    : [];
  if (breakdowns.length > 0) {
    const breakdownLabels = breakdowns
      .map((b) =>
        String(b?.display_name || b?.displayName || b?.name || b?.id || "").trim(),
      )
      .filter(Boolean);
    notices.push(
      breakdownLabels.length > 0
        ? `Breakdown (${breakdownLabels.join(", ")}) is not carried over; alerts evaluate across all groups.`
        : "Chart breakdown is not carried over; alerts evaluate across all groups.",
    );
  }

  if (metricType) {
    params.set("metric_type", metricType);
  }
  if (metric) {
    params.set("metric", metric);
  }

  const projectId = extractWidgetAlertProject(widget, dashboard);
  if (projectId) {
    params.set("project", projectId);
  }

  const widgetName = typeof widget?.name === "string" ? widget.name.trim() : "";
  if (widgetName) {
    params.set("name", `${widgetName} alert`);
  }

  const { filters, droppedFilters } = extractWidgetAlertFilters(widget);
  if (filters) {
    params.set("filters", JSON.stringify(filters));
  }
  for (const label of droppedFilters) {
    notices.push(`Filter not carried over: ${label}.`);
  }

  const uniqueNotices = Array.from(new Set(notices)).slice(
    0,
    MAX_PREFILL_NOTICES,
  );
  if (uniqueNotices.length > 0) {
    params.set("prefill_notice", JSON.stringify(uniqueNotices));
  }

  return `${paths.dashboard.alerts}?${params.toString()}`;
}
