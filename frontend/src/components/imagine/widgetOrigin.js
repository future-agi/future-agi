/**
 * Where an Imagine widget's content came from, and whether a view may show and
 * save it.
 *
 * ImagineTab stamps each widget whose content Falcon writes with `_source`:
 * the trace and project of the request that wrote it. A saved view keeps no
 * stamp (stripTraceContent drops it), since its widgets were saved from that
 * view's own project.
 *
 * Four kinds of widget, by where what they show comes from:
 *   - dynamic: a markdown widget with `dynamicAnalysis`, whose summary is
 *     written per trace and never saved;
 *   - bound: a `dataBinding` that resolveBindings fills from the trace on
 *     screen (see boundTraceKeys);
 *   - live trace: a type that draws the spans of the trace on screen, its
 *     config holding display options only (see LIVE_TRACE_TYPES);
 *   - static: anything else, shown with the config Falcon wrote into it.
 */

// Widget types drawn from the spans of the trace on screen. Their config
// holds display options, nothing written for one trace.
export const LIVE_TRACE_TYPES = ["timeline", "agent_graph", "span_tree"];

// Allowlisted display-only config keys preserved on bound widgets when showing
// on another trace and when saving. Excludes trace-derived values (value,
// series, categories, labels, items, rows, screenshotUrl, clicks) and any
// unbound trace prose (trend, unbound subtitle, donut centerLabel).
export const BOUND_DISPLAY_CONFIG_KEYS = {
  bar_chart: ["colors", "horizontal", "stacked"],
  line_chart: ["colors", "curve", "showMarkers"],
  area_chart: ["colors", "stacked"],
  pie_chart: ["colors"],
  donut_chart: ["colors"],
  metric_card: ["icon", "trendDirection"],
  key_value: [],
  data_table: ["columns"],
  screenshot_annotated: ["imageWidth", "imageHeight"],
};

// Allowlisted display-only config keys read by live-trace widget renderers.
export const LIVE_TRACE_CONFIG_KEYS = {
  span_tree: ["showMetrics", "visibleMetrics"],
  timeline: [],
  agent_graph: ["direction"],
};

// Allowlisted dataBinding keys read by resolveBindings per widget type.
export const BINDING_KEYS = {
  bar_chart: [
    "seriesFromSpans",
    "seriesFrom",
    "seriesConfig",
    "categoryPath",
    "labelFormat",
    "stacked",
  ],
  line_chart: [
    "seriesFromSpans",
    "seriesFrom",
    "seriesConfig",
    "categoryPath",
    "labelFormat",
    "stacked",
  ],
  area_chart: [
    "seriesFromSpans",
    "seriesFrom",
    "seriesConfig",
    "categoryPath",
    "labelFormat",
    "stacked",
  ],
  pie_chart: ["groupBy", "groupFrom", "aggregate", "centerLabel"],
  donut_chart: ["groupBy", "groupFrom", "aggregate", "centerLabel"],
  metric_card: [
    "compute",
    "valuePath",
    "valueFormat",
    "subtitleCompute",
    "subtitlePath",
    "subtitleFormat",
    "icon",
    "trendDirection",
  ],
  key_value: ["items"],
  data_table: ["columns", "rowsFromSpans", "rowsFrom"],
  screenshot_annotated: [
    "screenshotUrlPath",
    "clicksFromSpans",
    "imageWidth",
    "imageHeight",
  ],
};

const pickAllowed = (source, keys) => {
  if (!source || typeof source !== "object" || !keys?.length) return {};
  const next = {};
  for (const key of keys) {
    if (Object.prototype.hasOwnProperty.call(source, key)) {
      next[key] = source[key];
    }
  }
  return next;
};

export function sanitizeBoundConfig(widget) {
  return pickAllowed(
    widget?.config,
    BOUND_DISPLAY_CONFIG_KEYS[widget?.type] || [],
  );
}

export function sanitizeLiveTraceConfig(widget) {
  return pickAllowed(
    widget?.config,
    LIVE_TRACE_CONFIG_KEYS[widget?.type] || [],
  );
}

export function sanitizeDataBinding(widget) {
  const binding = widget?.dataBinding;
  if (!binding || typeof binding !== "object") return undefined;
  const allowedKeys = BINDING_KEYS[widget?.type];
  if (!allowedKeys) return undefined;
  const next = pickAllowed(binding, allowedKeys);
  if (widget.type === "key_value" && Array.isArray(next.items)) {
    next.items = next.items
      .filter((item) => item && typeof item === "object")
      .map((item) => pickAllowed(item, ["key", "valuePath", "format", "mono"]));
  }
  return next;
}

// The config keys resolveBindings fills from the trace on screen, by widget
// type, for a given binding. None when the binding reads nothing from the
// trace, such as a chart given its series outright: that widget is static.
const TRACE_KEYS = {
  bar_chart: (binding) =>
    binding.seriesFromSpans || binding.seriesFrom
      ? ["series", "categories"]
      : [],
  line_chart: (binding) => TRACE_KEYS.bar_chart(binding),
  area_chart: (binding) => TRACE_KEYS.bar_chart(binding),
  pie_chart: (binding) => (binding.groupBy ? ["series", "labels"] : []),
  donut_chart: (binding) => TRACE_KEYS.pie_chart(binding),
  metric_card: (binding) =>
    binding.subtitleCompute || binding.subtitlePath
      ? ["value", "subtitle"]
      : ["value"],
  key_value: () => ["items"],
  data_table: () => ["rows"],
  screenshot_annotated: () => ["screenshotUrl", "clicks"],
};

const has = (object, key) => Object.prototype.hasOwnProperty.call(object, key);

/** True only when content was written for this exact trace and project. */
export function isSameSource(source, current) {
  return (
    Boolean(source?.traceId) &&
    Boolean(source?.projectId) &&
    Boolean(current?.traceId) &&
    Boolean(current?.projectId) &&
    source.traceId === current.traceId &&
    source.projectId === current.projectId
  );
}

/** True only when content was written for a trace in this same project. */
export function isSameProject(source, current) {
  return (
    Boolean(source?.projectId) &&
    Boolean(current?.projectId) &&
    source.projectId === current.projectId
  );
}

export function isDynamicWidget(widget) {
  return Boolean(widget?.dynamicAnalysis) && widget?.type === "markdown";
}

/**
 * The config keys of `widget` that resolveBindings fills from the trace on
 * screen. What Falcon wrote under them is the data of the trace it was
 * written for, so a saved view drops it.
 */
export function boundTraceKeys(widget) {
  const binding = widget?.dataBinding;
  if (!binding || isDynamicWidget(widget) || !has(TRACE_KEYS, widget.type)) {
    return [];
  }
  return TRACE_KEYS[widget.type](binding);
}

export function isBoundWidget(widget) {
  return boundTraceKeys(widget).length > 0;
}

export function isLiveTraceWidget(widget) {
  return LIVE_TRACE_TYPES.includes(widget?.type);
}

export function isStaticWidget(widget) {
  return (
    !isDynamicWidget(widget) &&
    !isBoundWidget(widget) &&
    !isLiveTraceWidget(widget)
  );
}

/**
 * Whether a view on `origin` ({ traceId, projectId, saved }) may show and
 * save `widget`. Nothing written for another project ever may. A static
 * widget carries what Falcon wrote for one trace, so it may only on that same
 * trace; a bound, live-trace or dynamic one is a definition that reads the
 * trace on screen, so any trace of the project will do. A widget with no
 * stamp may only as a saved view's own widget.
 */
export function showsInView(widget, origin) {
  const source = widget?._source;
  if (!source) return Boolean(origin?.saved);
  if (isStaticWidget(widget)) return isSameSource(source, origin);
  return isSameProject(source, origin);
}
