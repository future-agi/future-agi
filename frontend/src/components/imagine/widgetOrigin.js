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
