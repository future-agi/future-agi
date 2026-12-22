import { paths } from "src/routes/paths";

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

export function canCreateAlertFromWidget(widget) {
  return Boolean(widget && widget.query_config?.source !== "sql");
}

export function mapWidgetMetricToAlertPrefill(metric) {
  if (!metric || typeof metric !== "object") {
    return { metricType: "", metric: "" };
  }

  const rawType = String(metric.type || metric.category || "")
    .trim()
    .toLowerCase();

  if (rawType === "eval_metric" || rawType === "evalmetric") {
    const evalIdentifier =
      metric.display_name || metric.displayName || metric.name || metric.id || "";
    return {
      metricType: "evaluation_metrics",
      metric: String(evalIdentifier).trim(),
    };
  }

  if (rawType === "annotation_metric" || rawType === "annotationmetric") {
    return {
      metricType: "annotation_score",
      metric: "",
    };
  }

  const candidates = [metric.id, metric.name];
  for (const candidate of candidates) {
    if (typeof candidate !== "string") continue;
    const normalized = candidate.trim().toLowerCase();
    if (SYSTEM_METRIC_TO_ALERT_TYPE[normalized]) {
      return {
        metricType: SYSTEM_METRIC_TO_ALERT_TYPE[normalized],
        metric: "",
      };
    }
  }

  return { metricType: "", metric: "" };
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

  for (const item of rawFilters) {
    const filter = unwrapFilter(item);
    if (!filter) continue;
    const config = filter.filter_config || filter.filterConfig || {};
    const columnId = String(
      filter.column_id || filter.columnId || filter.metric_name || filter.id || "",
    ).trim();
    if (!columnId) continue;

    const normalizedCol = columnId.toLowerCase();
    const filterValue =
      "filter_value" in config ? config.filter_value : config.filterValue;
    const filterOp = config.filter_op || config.filterOp || "equals";
    const filterType = config.filter_type || config.filterType || "text";
    const colType = String(config.col_type || config.colType || "")
      .trim()
      .toUpperCase();

    if (OBSERVATION_TYPE_COLUMNS.has(normalizedCol)) {
      const values = Array.isArray(filterValue) ? filterValue : [filterValue];
      for (const value of values) {
        const str = value == null ? "" : String(value).trim();
        if (str && !seenObservationTypes.has(str)) {
          seenObservationTypes.add(str);
          observationTypes.push(str);
        }
      }
      continue;
    }

    if (
      colType === "SPAN_ATTRIBUTE" ||
      String(filter.type || "").toLowerCase() === "custom_attribute"
    ) {
      const hasValue =
        filterValue !== undefined &&
        filterValue !== null &&
        String(filterValue).trim() !== "";
      if (!hasValue) continue;
      const entry = {
        column_id: columnId,
        filter_config: {
          filter_type: filterType,
          filter_op: filterOp,
          filter_value: filterValue,
          col_type: "SPAN_ATTRIBUTE",
        },
      };
      const key = JSON.stringify(entry);
      if (!seenSpanAttrs.has(key)) {
        seenSpanAttrs.add(key);
        spanAttributesFilters.push(entry);
      }
    }
  }

  if (observationTypes.length === 0 && spanAttributesFilters.length === 0) {
    return null;
  }

  return {
    ...(observationTypes.length > 0 && { observation_type: observationTypes }),
    ...(spanAttributesFilters.length > 0 && {
      span_attributes_filters: spanAttributesFilters,
    }),
  };
}

export function buildWidgetAlertCreateUrl(widget, dashboard) {
  const params = new URLSearchParams({ create: "1" });
  const primaryMetric = Array.isArray(widget?.query_config?.metrics)
    ? widget.query_config.metrics[0]
    : null;
  const { metricType, metric } = mapWidgetMetricToAlertPrefill(primaryMetric);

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

  const filters = extractWidgetAlertFilters(widget);
  if (filters) {
    params.set("filters", JSON.stringify(filters));
  }

  return `${paths.dashboard.alerts}?${params.toString()}`;
}
