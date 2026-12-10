/**
 * Data binding resolver for Imagine widgets.
 *
 * Widgets can have either:
 *   - `config` (static, hardcoded data) — rendered as-is
 *   - `dataBinding` (dynamic) — resolved against the current trace data
 *
 * This makes saved views work across any trace.
 */

import {
  CONTENT_UNAVAILABLE_VALUE,
  isSideUnavailable,
  unavailableSideForKey,
} from "src/components/traceDetailDrawer/contentUnavailable";

// ---------------------------------------------------------------------------
// Context builder — flattens trace data into a queryable shape
// ---------------------------------------------------------------------------

function getSpan(entry) {
  return entry?.observation_span || entry?.observation_span || {};
}

function flattenSpans(entries, result = []) {
  if (!entries) return result;
  for (const entry of entries) {
    const span = getSpan(entry);
    if (span?.id) result.push(span);
    if (entry.children?.length) flattenSpans(entry.children, result);
  }
  return result;
}

function buildContext(traceData) {
  if (!traceData) return { spans: [], summary: {}, trace: {}, rootSpan: {} };

  const rawSpans =
    traceData.spans ||
    traceData.observation_spans ||
    traceData.observation_spans ||
    [];
  const spans = flattenSpans(rawSpans);
  const summary = traceData.summary || {};
  const trace = traceData.trace || {};
  const rootSpan = spans[0] || {};

  // Shortcut for voice calls — traceData.transcript or traceData.trace.transcript
  const transcript = traceData.transcript || trace.transcript || [];

  return { spans, summary, trace, rootSpan, transcript };
}

// ---------------------------------------------------------------------------
// Path resolver — "summary.totalDurationMs" → value
// ---------------------------------------------------------------------------

// A span (or trace header) lists under `content_unavailable` each side whose
// full content could not be read; its value there is only the stored
// preview. A path that reads such a side, directly or through the span's
// attribute bag, binds CONTENT_UNAVAILABLE_VALUE instead and reports the side.
const ATTRIBUTE_BAGS = new Set(["span_attributes", "eval_attributes"]);

function unavailableSideAt(node, restParts) {
  if (!node || typeof node !== "object") return null;
  const sides = node.content_unavailable ?? node.contentUnavailable;
  if (!sides) return null;
  const keys = restParts.map(toSnakeCase);
  const tail = ATTRIBUTE_BAGS.has(keys[0]) ? keys.slice(1) : keys;
  return unavailableSideForKey(sides, tail.join("."));
}

function getPath(obj, path, onUnavailable) {
  if (!obj || !path) return undefined;
  const parts = path.split(".");
  let current = obj;
  for (let i = 0; i < parts.length; i += 1) {
    if (current == null) return undefined;
    const side = unavailableSideAt(current, parts.slice(i));
    if (side) {
      onUnavailable?.(side);
      return CONTENT_UNAVAILABLE_VALUE;
    }
    const part = parts[i];
    // Support both camelCase and snake_case
    current =
      current[part] ?? current[toSnakeCase(part)] ?? current[toCamelCase(part)];
  }
  return current;
}

function toSnakeCase(str) {
  return str.replace(/([A-Z])/g, "_$1").toLowerCase();
}

function toCamelCase(str) {
  return str.replace(/_([a-z])/g, (_, c) => c.toUpperCase());
}

// ---------------------------------------------------------------------------
// Format helpers
// ---------------------------------------------------------------------------

function formatValue(value, format) {
  if (value == null) return "—";
  if (!format) return String(value);

  if (format.includes("{value}")) {
    return format.replace("{value}", value);
  }
  if (format === "datetime") {
    try {
      return new Date(value).toLocaleString();
    } catch {
      return String(value);
    }
  }
  if (format.startsWith("boolean:")) {
    const [trueLabel, falseLabel] = format.slice(8).split("|");
    return value ? trueLabel : falseLabel;
  }
  if (format.startsWith("truncate:")) {
    const max = parseInt(format.slice(9), 10) || 80;
    const str = typeof value === "string" ? value : JSON.stringify(value);
    return str.length > max ? str.slice(0, max) + "..." : str;
  }
  return String(value);
}

// ---------------------------------------------------------------------------
// Compute expression evaluator
// Handles: "max(spans.latency_ms)", "sum(spans.total_tokens, observation_type=llm)",
//          "summary.totalDurationMs - max(spans.latency_ms, observation_type=llm)"
// ---------------------------------------------------------------------------

function filterSpans(spans, filterExpr, read = getPath) {
  if (!filterExpr) return spans;
  // Parse "field=value" filter
  const [field, value] = filterExpr.split("=").map((s) => s.trim());
  return spans.filter((s) => {
    const v = read(s, field);
    return String(v).toLowerCase() === value.toLowerCase();
  });
}

function evalAggregate(funcName, spans, fieldPath, filterExpr, read = getPath) {
  const filtered = filterSpans(spans, filterExpr, read);
  const values = filtered.map((s) => {
    const v = read(s, fieldPath);
    return typeof v === "number" ? v : parseFloat(v) || 0;
  });
  if (!values.length) return 0;
  switch (funcName) {
    case "max":
      return Math.max(...values);
    case "min":
      return Math.min(...values);
    case "sum":
      return values.reduce((a, b) => a + b, 0);
    case "avg":
      return values.reduce((a, b) => a + b, 0) / values.length;
    case "count":
      return values.length;
    default:
      return 0;
  }
}

function evaluateCompute(expr, ctx) {
  if (!expr) return undefined;
  const read = ctx.read || getPath;

  // Replace aggregate functions: max(spans.field, filter) → number
  let resolved = expr.replace(
    /(max|min|sum|avg|count)\(spans\.(\w+)(?:\s*,\s*([^)]+))?\)/g,
    (_, func, field, filter) =>
      String(evalAggregate(func, ctx.spans, field, filter, read)),
  );

  // Replace path references: summary.totalDurationMs → number
  resolved = resolved.replace(/([a-zA-Z][\w.]+)/g, (match) => {
    // Skip if it's already a number
    if (/^\d+(\.\d+)?$/.test(match)) return match;
    const val = read(ctx, match);
    return val != null ? String(val) : match;
  });

  // Evaluate simple arithmetic (only +, -, *, /)
  try {
    if (/^[\d\s+\-*/.()]+$/.test(resolved)) {
      // Safe arithmetic eval without Function constructor
      // Split into tokens and compute left-to-right
      const num = resolved
        .replace(/\s/g, "")
        .split(/([+\-*/])/)
        .filter(Boolean)
        .reduce((acc, token, i, arr) => {
          if (i === 0) return parseFloat(token);
          const op = arr[i - 1];
          const val = parseFloat(token);
          if (isNaN(val)) return acc;
          if (op === "+") return acc + val;
          if (op === "-") return acc - val;
          if (op === "*") return acc * val;
          if (op === "/") return val !== 0 ? acc / val : acc;
          return acc;
        }, 0);
      if (!isNaN(num)) return Math.round(num * 100) / 100; // round to 2 decimals
    }
  } catch {
    /* ignore */
  }

  // If not arithmetic, return as string
  return isNaN(Number(resolved)) ? resolved : Number(resolved);
}

// ---------------------------------------------------------------------------
// Widget-specific resolvers
// ---------------------------------------------------------------------------

function resolveChartBinding(binding, ctx) {
  const { seriesFromSpans, seriesFrom, categoryPath, labelFormat } = binding;
  const read = ctx.read || getPath;

  // Determine the source array: spans (default) or a named context path (e.g. "transcript")
  let sourceItems;
  if (seriesFromSpans) {
    sourceItems = ctx.spans;
  } else if (seriesFrom) {
    const resolved = read(ctx, seriesFrom);
    sourceItems = Array.isArray(resolved) ? resolved : [];
  }

  if (!sourceItems) {
    // Passthrough: binding already has resolved series/categories (e.g. from Falcon)
    if (binding.series)
      return { series: binding.series, categories: binding.categories || [] };
    return {};
  }

  const seriesConfigs = Array.isArray(seriesFromSpans || binding.seriesConfig)
    ? seriesFromSpans || binding.seriesConfig
    : [seriesFromSpans || binding.seriesConfig].filter(Boolean);
  const series = seriesConfigs.map((s) => ({
    name: s.name || "Value",
    data: sourceItems.map((item) => {
      const val = read(item, s.valuePath);
      return typeof val === "number" ? val : parseFloat(val) || 0;
    }),
  }));

  const categories = sourceItems.map((item) => {
    if (labelFormat) {
      return labelFormat.replace(
        /\{(\w+)\}/g,
        (_, key) => read(item, key) ?? key,
      );
    }
    return read(item, categoryPath || "name") || "unknown";
  });

  return { series, categories, ...(binding.stacked && { stacked: true }) };
}

function resolvePieBinding(binding, ctx) {
  const { groupBy, groupFrom, aggregate } = binding;
  if (!groupBy) return {};
  const read = ctx.read || getPath;

  // Determine source items: spans (default) or a named context path
  let sourceItems;
  if (groupFrom) {
    const resolved = read(ctx, groupFrom);
    sourceItems = Array.isArray(resolved) ? resolved : [];
  } else {
    sourceItems = ctx.spans;
  }

  const groups = {};
  for (const item of sourceItems) {
    const key = read(item, groupBy) || item[groupBy] || "unknown";
    if (!groups[key]) groups[key] = { count: 0, sum: 0 };
    groups[key].count += 1;

    if (aggregate?.startsWith("sum:")) {
      const sumField = aggregate.slice(4);
      const val = read(item, sumField);
      groups[key].sum += typeof val === "number" ? val : parseFloat(val) || 0;
    }
  }

  const labels = Object.keys(groups);
  const series = labels.map((key) =>
    aggregate?.startsWith("sum:") ? groups[key].sum : groups[key].count,
  );

  return {
    series,
    labels,
    ...(binding.centerLabel && { centerLabel: binding.centerLabel }),
  };
}

function resolveMetricBinding(binding, ctx) {
  const read = ctx.read || getPath;
  // Support both simple path and computed expressions
  let rawValue;
  if (binding.compute) {
    rawValue = evaluateCompute(binding.compute, ctx);
  } else {
    rawValue = read(ctx, binding.valuePath);
  }
  const value = formatValue(rawValue, binding.valueFormat);

  const result = { value };

  if (binding.subtitleCompute) {
    result.subtitle = formatValue(
      evaluateCompute(binding.subtitleCompute, ctx),
      binding.subtitleFormat,
    );
  } else if (binding.subtitlePath) {
    const rawSub = read(ctx, binding.subtitlePath);
    result.subtitle = formatValue(rawSub, binding.subtitleFormat);
  }
  if (binding.icon) result.icon = binding.icon;
  if (binding.trendDirection) result.trendDirection = binding.trendDirection;

  return result;
}

function resolveKeyValueBinding(binding, ctx) {
  const read = ctx.read || getPath;
  const items = (binding.items || []).map((item) => {
    const rawValue = read(ctx, item.valuePath);
    return {
      key: item.key,
      value: formatValue(rawValue, item.format),
      mono: item.mono,
    };
  });
  return { items };
}

function resolveTableBinding(binding, ctx) {
  const columns = binding.columns || [];
  const read = ctx.read || getPath;

  // Determine the source array: spans (default) or a named context path (e.g. "transcript")
  let sourceItems;
  if (binding.rowsFromSpans) {
    sourceItems = ctx.spans;
  } else if (binding.rowsFrom) {
    const resolved = read(ctx, binding.rowsFrom);
    sourceItems = Array.isArray(resolved) ? resolved : [];
  }

  const rows = sourceItems
    ? sourceItems.map((item) => {
        const row = {};
        for (const col of columns) {
          const field = typeof col === "string" ? col : col.field;
          row[field] = read(item, field) ?? item[field] ?? "—";
        }
        return row;
      })
    : [];

  return { columns, rows };
}

function resolveScreenshotBinding(binding, ctx) {
  const { screenshotUrlPath, clicksFromSpans, imageWidth, imageHeight } =
    binding;
  const read = ctx.read || getPath;

  // Get screenshot URL from a specific span or trace attribute
  let screenshotUrl = null;
  if (screenshotUrlPath) {
    screenshotUrl = read(ctx, screenshotUrlPath);
    // If path points to a span field, check each span for the first screenshot
    if (!screenshotUrl) {
      for (const span of ctx.spans) {
        const url = read(span, screenshotUrlPath);
        if (
          url &&
          typeof url === "string" &&
          (url.startsWith("http") || url.startsWith("data:"))
        ) {
          screenshotUrl = url;
          break;
        }
      }
    }
  }

  // Extract clicks from spans
  const clicks = [];
  if (clicksFromSpans) {
    const { xPath, yPath, labelPath, actionPath, filterType } = clicksFromSpans;
    let step = 0;
    for (const span of ctx.spans) {
      // Optionally filter to specific span types (e.g., only "tool" spans)
      if (
        filterType &&
        (span.observation_type || span.observation_type) !== filterType
      )
        continue;

      // Try to extract coordinates from input (CUA stores actions in input)
      let x, y, action, label;

      // Direct path extraction
      if (xPath && yPath) {
        x = read(span, xPath);
        y = read(span, yPath);
        // A coordinate read from a preview-only side is no coordinate.
        if (x === CONTENT_UNAVAILABLE_VALUE) x = undefined;
        if (y === CONTENT_UNAVAILABLE_VALUE) y = undefined;
      }

      // A preview-only input has no reliable coordinates; never parse it.
      const inputUnavailable = isSideUnavailable(span, "input");
      if (inputUnavailable && (x == null || y == null)) {
        ctx.onUnavailable?.("input");
      }

      // Try parsing input JSON for coordinates
      if (!inputUnavailable && (x == null || y == null)) {
        try {
          const input =
            typeof span.input === "string"
              ? JSON.parse(span.input)
              : span.input;
          if (input) {
            x = x ?? input.x ?? input.coordinate?.[0] ?? input.coordinates?.x;
            y = y ?? input.y ?? input.coordinate?.[1] ?? input.coordinates?.y;
            action = input.action || input.type;
          }
        } catch {
          /* not JSON */
        }
      }

      if (x != null && y != null) {
        step++;
        label = labelPath ? read(span, labelPath) : span.name;
        action = action || (actionPath ? read(span, actionPath) : undefined);
        clicks.push({
          x: Number(x),
          y: Number(y),
          step,
          label: label || `Step ${step}`,
          action,
          status: span.status,
          id: span.id,
        });
      }
    }
  }

  return {
    screenshotUrl,
    clicks,
    imageWidth: imageWidth || 1920,
    imageHeight: imageHeight || 1080,
  };
}

// ---------------------------------------------------------------------------
// Main resolver
// ---------------------------------------------------------------------------

// True only when content was written for exactly this trace in this project.
function isSameSource(source, current) {
  return (
    Boolean(source?.traceId) &&
    source.traceId === current.traceId &&
    source.projectId === current.projectId
  );
}

/**
 * @param {Array} widgets
 * @param {Object} traceData
 * @param {Function} [getAnalysisCache] - (widgetId) => cachedContent or null
 * @param {Object} [draftSource] - { traceId, projectId } on screen, given only
 *   for a view that is not saved yet
 */
export function resolveBindings(
  widgets,
  traceData,
  getAnalysisCache,
  draftSource,
) {
  if (!widgets?.length) return widgets;

  const baseCtx = buildContext(traceData);

  return widgets.map((widget) => {
    // No binding and no dynamic analysis — return as-is
    if (!widget.dataBinding && !widget.dynamicAnalysis) return widget;

    const resolved = { ...widget, config: { ...(widget.config || {}) } };
    const binding = widget.dataBinding;

    // Handle dynamic analysis — for a saved view the cache is the ONLY source
    // of truth per trace
    if (widget.dynamicAnalysis && widget.type === "markdown") {
      // A view that is not saved yet cannot run analysis. It shows the summary
      // Falcon wrote for exactly this trace and project, or asks to be saved.
      if (draftSource) {
        const content = widget.config?.content;
        if (content && isSameSource(widget._source, draftSource)) {
          resolved.config = { content };
        } else {
          resolved._needsSave = true;
          resolved.config = {};
        }
        return resolved;
      }
      if (getAnalysisCache) {
        const cached = getAnalysisCache(widget.id);
        if (cached) {
          resolved.config = { content: cached };
          return resolved;
        }
      }
      // No cache for this trace — needs analysis run
      resolved._needsAnalysis = true;
      resolved.config = {};
      return resolved;
    }

    if (!binding) return resolved;

    // Record each preview-only side this widget's binding reads; the bound
    // value is CONTENT_UNAVAILABLE_VALUE and the canvas shows the marker.
    // Only the resolved copy carries it, never the saved widget.
    const unavailable = new Set();
    const onUnavailable = (side) => unavailable.add(side);
    const ctx = {
      ...baseCtx,
      onUnavailable,
      read: (obj, path) => getPath(obj, path, onUnavailable),
    };

    switch (widget.type) {
      case "screenshot_annotated":
        resolved.config = {
          ...resolved.config,
          ...resolveScreenshotBinding(binding, ctx),
        };
        break;
      case "bar_chart":
      case "line_chart":
      case "area_chart":
        resolved.config = {
          ...resolved.config,
          ...resolveChartBinding(binding, ctx),
        };
        break;

      case "pie_chart":
      case "donut_chart":
        resolved.config = {
          ...resolved.config,
          ...resolvePieBinding(binding, ctx),
        };
        break;

      case "metric_card":
        resolved.config = {
          ...resolved.config,
          ...resolveMetricBinding(binding, ctx),
        };
        break;

      case "key_value":
        resolved.config = {
          ...resolved.config,
          ...resolveKeyValueBinding(binding, ctx),
        };
        break;

      case "data_table":
        resolved.config = {
          ...resolved.config,
          ...resolveTableBinding(binding, ctx),
        };
        break;

      case "markdown":
        if (widget.dynamicAnalysis) {
          resolved._needsAnalysis = true;
          resolved.config = { content: "*Analyzing trace...*" };
        }
        break;

      default:
        break;
    }

    if (unavailable.size) resolved.contentUnavailable = [...unavailable];
    return resolved;
  });
}

export { buildContext, getPath, flattenSpans };
