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
import {
  isBoundWidget,
  isLiveTraceWidget,
  isSameSource,
  sanitizeBoundConfig,
  sanitizeLiveTraceConfig,
} from "./widgetOrigin";

// ---------------------------------------------------------------------------
// Context builder — flattens trace data into a queryable shape
// ---------------------------------------------------------------------------

// Trace trees wrap each span as { observation_span, children }. Voice and chat
// call detail sends the span objects themselves as a flat list.
function getSpan(entry) {
  if (entry?.observation_span) return entry.observation_span;
  return entry?.id ? entry : {};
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

  // Only server-built trace and span nodes may carry authoritative
  // `content_unavailable` markers; keys of the same name inside span content
  // or attribute bags are user data and must not trigger redaction or chips.
  const serverNodes = new WeakSet();
  for (const span of spans) {
    if (span && typeof span === "object") serverNodes.add(span);
  }
  if (trace && typeof trace === "object") serverNodes.add(trace);

  return { spans, summary, trace, rootSpan, transcript, serverNodes };
}

// ---------------------------------------------------------------------------
// Path resolver — "summary.totalDurationMs" → value
// ---------------------------------------------------------------------------

// Attribute bags whose keys describe the object that holds them.
const ATTRIBUTE_BAG_KEYS = new Set(["span_attributes", "eval_attributes"]);

// Sides a node lists under `content_unavailable` (or `contentUnavailable`).
function listedUnavailableSides(node) {
  return node?.content_unavailable ?? node?.contentUnavailable;
}

// The side listed on `node` that the remaining path `parts` reads, else null.
// A leading attribute bag segment is dropped, so `span_attributes.input.value`
// is judged as `input.value`. When `serverNodes` is provided, only server-built
// nodes are consulted so nested span content or attributes cannot spoof chips.
function unavailableSideAt(node, parts, serverNodes) {
  if (serverNodes && (!node || typeof node !== "object" || !serverNodes.has(node))) {
    return null;
  }
  const sides = listedUnavailableSides(node);
  if (sides == null) return null;
  const keys = parts.map(toSnakeCase);
  if (ATTRIBUTE_BAG_KEYS.has(keys[0])) keys.shift();
  return unavailableSideForKey(sides, keys.join("."));
}

// Reads `path` from `obj`. A path that reads a side its object lists under
// `content_unavailable` yields CONTENT_UNAVAILABLE_VALUE, never the stored
// preview, and reports the side to `onUnavailable`.
function getPath(obj, path, onUnavailable, serverNodes) {
  if (!obj || !path) return undefined;
  const parts = path.split(".");
  let current = obj;
  for (let i = 0; i < parts.length; i += 1) {
    if (current == null) return undefined;
    const side = unavailableSideAt(current, parts.slice(i), serverNodes);
    if (side) {
      if (typeof onUnavailable === "function") onUnavailable(side);
      return CONTENT_UNAVAILABLE_VALUE;
    }
    const part = parts[i];
    // Support both camelCase and snake_case
    current =
      current[part] ?? current[toSnakeCase(part)] ?? current[toCamelCase(part)];
  }
  return current;
}

// The widget's unavailability-aware reader, or plain getPath outside a widget.
function readerFor(ctx) {
  return typeof ctx?.read === "function" ? ctx.read : getPath;
}

// A copy of `value` in which every key that reads a listed side holds
// CONTENT_UNAVAILABLE_VALUE, never the stored preview; each replaced side is
// reported to `onUnavailable`. A key is judged against `value` itself and,
// when given, against `holder`, the node that holds `value` under `key` (a
// span's attribute bag lists nothing itself). Nothing is changed in place.
function redactUnavailable(value, onUnavailable, holder, key, serverNodes) {
  if (value == null || typeof value !== "object") return value;
  if (Array.isArray(value)) {
    return value.map((item) =>
      redactUnavailable(item, onUnavailable, undefined, undefined, serverNodes),
    );
  }
  const out = {};
  for (const [childKey, child] of Object.entries(value)) {
    const side =
      unavailableSideAt(value, [childKey], serverNodes) ??
      unavailableSideAt(holder, [key, childKey], serverNodes);
    if (side) {
      if (typeof onUnavailable === "function") onUnavailable(side);
      out[childKey] = CONTENT_UNAVAILABLE_VALUE;
    } else {
      out[childKey] = redactUnavailable(
        child,
        onUnavailable,
        value,
        childKey,
        serverNodes,
      );
    }
  }
  return out;
}

// Reads `path` for display. A path that stops at an object (a span, the
// trace, the span list, an attribute bag) yields a redacted copy of it, so no
// listed side's preview reaches a resolved config. Source arrays are read
// with `readerFor` instead, so they mark nothing by themselves.
function readShown(ctx, obj, path) {
  const value = readerFor(ctx)(obj, path);
  if (value == null || typeof value !== "object") return value;
  const parts = path.split(".");
  const key = parts.pop();
  const holder = parts.length
    ? getPath(obj, parts.join("."), undefined, ctx?.serverNodes)
    : obj;
  return redactUnavailable(
    value,
    ctx?.onUnavailable,
    holder,
    key,
    ctx?.serverNodes,
  );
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

function filterSpans(spans, filterExpr, ctx) {
  if (!filterExpr) return spans;
  const read = readerFor(ctx);
  // Parse "field=value" filter
  const [field, value] = filterExpr.split("=").map((s) => s.trim());
  return spans.filter((s) => {
    const v = read(s, field);
    return String(v).toLowerCase() === value.toLowerCase();
  });
}

function evalAggregate(funcName, spans, fieldPath, filterExpr, ctx) {
  const read = readerFor(ctx);
  const filtered = filterSpans(spans, filterExpr, ctx);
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

function tokenizeArithmetic(input) {
  const tokens = [];
  let i = 0;
  while (i < input.length) {
    const ch = input[i];
    if (/\s/.test(ch)) {
      i += 1;
      continue;
    }
    if ("+-*/()".includes(ch)) {
      tokens.push({ type: "op", value: ch });
      i += 1;
      continue;
    }
    if ((ch >= "0" && ch <= "9") || ch === ".") {
      const start = i;
      let seenDot = false;
      while (i < input.length) {
        const c = input[i];
        if (c >= "0" && c <= "9") {
          i += 1;
        } else if (c === "." && !seenDot) {
          seenDot = true;
          i += 1;
        } else {
          break;
        }
      }
      const raw = input.slice(start, i);
      if (raw === "." || input[i] === ".") return null;
      const num = Number(raw);
      if (!Number.isFinite(num)) return null;
      tokens.push({ type: "num", value: num });
      continue;
    }
    return null;
  }
  return tokens;
}

function evaluateArithmetic(input) {
  const tokens = tokenizeArithmetic(input);
  if (!tokens || tokens.length === 0) return undefined;

  let pos = 0;

  function peek() {
    return tokens[pos];
  }

  function consume() {
    const token = tokens[pos];
    pos += 1;
    return token;
  }

  function parseExpression() {
    let left = parseTerm();
    if (left === undefined) return undefined;
    while (
      peek()?.type === "op" &&
      (peek().value === "+" || peek().value === "-")
    ) {
      const op = consume().value;
      const right = parseTerm();
      if (right === undefined) return undefined;
      left = op === "+" ? left + right : left - right;
    }
    return left;
  }

  function parseTerm() {
    let left = parseUnary();
    if (left === undefined) return undefined;
    while (
      peek()?.type === "op" &&
      (peek().value === "*" || peek().value === "/")
    ) {
      const op = consume().value;
      const right = parseUnary();
      if (right === undefined) return undefined;
      if (op === "/") {
        if (right === 0) return undefined;
        left = left / right;
      } else {
        left = left * right;
      }
    }
    return left;
  }

  function parseUnary() {
    if (
      peek()?.type === "op" &&
      (peek().value === "+" || peek().value === "-")
    ) {
      const op = consume().value;
      const val = parseUnary();
      if (val === undefined) return undefined;
      return op === "-" ? -val : val;
    }
    return parsePrimary();
  }

  function parsePrimary() {
    const token = peek();
    if (!token) return undefined;
    if (token.type === "num") {
      consume();
      return token.value;
    }
    if (token.type === "op" && token.value === "(") {
      consume();
      const val = parseExpression();
      if (val === undefined) return undefined;
      if (peek()?.type !== "op" || peek().value !== ")") return undefined;
      consume();
      return val;
    }
    return undefined;
  }

  const result = parseExpression();
  if (
    result === undefined ||
    pos !== tokens.length ||
    !Number.isFinite(result)
  ) {
    return undefined;
  }
  return result;
}

function evaluateCompute(expr, ctx) {
  if (!expr) return undefined;
  const read = readerFor(ctx);

  // Replace aggregate functions: max(spans.field, filter) → number
  let noMatchingSpans = false;
  let resolved = expr.replace(
    /(max|min|sum|avg|count)\(spans\.(\w+)(?:\s*,\s*([^)]+))?\)/g,
    (_, func, field, filter) => {
      if (!filterSpans(ctx.spans, filter, ctx).length) noMatchingSpans = true;
      return String(evalAggregate(func, ctx.spans, field, filter, ctx));
    },
  );
  // An aggregate over no spans has no value: show "—" (formatValue), not a
  // made-up 0 such as "0ms" or "0 turns".
  if (noMatchingSpans) return undefined;

  // Replace path references: summary.totalDurationMs → number
  resolved = resolved.replace(/([a-zA-Z][\w.]+)/g, (match) => {
    // Skip if it's already a number
    if (/^\d+(\.\d+)?$/.test(match)) return match;
    const val = read(ctx, match);
    return val != null ? String(val) : match;
  });

  // Evaluate arithmetic with standard operator precedence and parentheses
  if (/^[\d\s+\-*/.()]+$/.test(resolved)) {
    const num = evaluateArithmetic(resolved);
    if (num === undefined) return undefined;
    const rounded = Math.round(num * 100) / 100;
    return rounded === 0 ? 0 : rounded;
  }

  // If not arithmetic, return as string
  return isNaN(Number(resolved)) ? resolved : Number(resolved);
}

// ---------------------------------------------------------------------------
// Widget-specific resolvers
// ---------------------------------------------------------------------------

function resolveChartBinding(binding, ctx) {
  const { seriesFromSpans, seriesFrom, categoryPath, labelFormat } = binding;
  const read = readerFor(ctx);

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
    return readShown(ctx, item, categoryPath || "name") || "unknown";
  });

  return { series, categories, ...(binding.stacked && { stacked: true }) };
}

function resolvePieBinding(binding, ctx) {
  const { groupBy, groupFrom, aggregate } = binding;
  if (!groupBy) return {};
  const read = readerFor(ctx);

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
  // Support both simple path and computed expressions
  let rawValue;
  if (binding.compute) {
    rawValue = evaluateCompute(binding.compute, ctx);
  } else {
    rawValue = readShown(ctx, ctx, binding.valuePath);
  }
  const value = formatValue(rawValue, binding.valueFormat);

  const result = { value };

  if (binding.subtitleCompute) {
    result.subtitle = formatValue(
      evaluateCompute(binding.subtitleCompute, ctx),
      binding.subtitleFormat,
    );
  } else if (binding.subtitlePath) {
    const rawSub = readShown(ctx, ctx, binding.subtitlePath);
    result.subtitle = formatValue(rawSub, binding.subtitleFormat);
  }
  if (binding.icon) result.icon = binding.icon;
  if (binding.trendDirection) result.trendDirection = binding.trendDirection;

  return result;
}

function resolveKeyValueBinding(binding, ctx) {
  const items = (binding.items || []).map((item) => {
    const rawValue = readShown(ctx, ctx, item.valuePath);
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
  const read = readerFor(ctx);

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
          row[field] = readShown(ctx, item, field) ?? item[field] ?? "—";
        }
        return row;
      })
    : [];

  return { columns, rows };
}

// An explicit coordinate read; the unavailable value counts as missing.
function asCoordinate(value) {
  return value === CONTENT_UNAVAILABLE_VALUE ? undefined : value;
}

function resolveScreenshotBinding(binding, ctx) {
  const { screenshotUrlPath, clicksFromSpans, imageWidth, imageHeight } =
    binding;
  const read = readerFor(ctx);

  // Get screenshot URL from a specific span or trace attribute
  let screenshotUrl = null;
  if (screenshotUrlPath) {
    screenshotUrl = readShown(ctx, ctx, screenshotUrlPath);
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

      // Direct path extraction; an unavailable value is no coordinate
      if (xPath && yPath) {
        x = asCoordinate(read(span, xPath));
        y = asCoordinate(read(span, yPath));
      }

      // A listed input holds only a truncated preview: never parse it
      const inputUnavailable = isSideUnavailable(
        { content_unavailable: listedUnavailableSides(span) },
        "input",
      );
      if (inputUnavailable && (x == null || y == null)) {
        ctx.onUnavailable?.("input");
        continue;
      }

      // Try parsing input JSON for coordinates
      if (x == null || y == null) {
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
        label = labelPath ? readShown(ctx, span, labelPath) : span.name;
        action =
          action || (actionPath ? readShown(ctx, span, actionPath) : undefined);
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
    if (isLiveTraceWidget(widget)) {
      return { ...widget, config: sanitizeLiveTraceConfig(widget) };
    }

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

    if (isLiveTraceWidget(widget)) {
      resolved.config = sanitizeLiveTraceConfig(widget);
      return resolved;
    }

    if (!binding) return resolved;

    // Sides this widget read but could not show; fresh per widget.
    const unavailable = new Set();
    const onUnavailable = (side) => unavailable.add(side);
    const ctx = {
      ...baseCtx,
      onUnavailable,
      read: (obj, path) =>
        getPath(obj, path, onUnavailable, baseCtx.serverNodes),
    };

    const baseConfig = isBoundWidget(widget)
      ? sanitizeBoundConfig(widget)
      : resolved.config;

    switch (widget.type) {
      case "screenshot_annotated":
        resolved.config = {
          ...baseConfig,
          ...resolveScreenshotBinding(binding, ctx),
        };
        break;
      case "bar_chart":
      case "line_chart":
      case "area_chart":
        resolved.config = {
          ...baseConfig,
          ...resolveChartBinding(binding, ctx),
        };
        break;

      case "pie_chart":
      case "donut_chart":
        resolved.config = {
          ...baseConfig,
          ...resolvePieBinding(binding, ctx),
        };
        break;

      case "metric_card":
        resolved.config = {
          ...baseConfig,
          ...resolveMetricBinding(binding, ctx),
        };
        break;

      case "key_value":
        resolved.config = {
          ...baseConfig,
          ...resolveKeyValueBinding(binding, ctx),
        };
        break;

      case "data_table":
        resolved.config = {
          ...baseConfig,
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

    // Only the resolved copy carries the marker, and only when non-empty.
    if (unavailable.size) {
      resolved.contentUnavailable = [...unavailable];
    } else {
      delete resolved.contentUnavailable;
    }

    return resolved;
  });
}

export { buildContext, getPath, flattenSpans };
