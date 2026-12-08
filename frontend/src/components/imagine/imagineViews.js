/**
 * Imagine widgets are kept per view: the unsaved (draft) view under
 * `DRAFT_VIEW` and each saved view under its id. Two drawers open on
 * different views then each show their own widgets.
 */
export const DRAFT_VIEW = "__draft__";

/**
 * The widget-state key of a saved view, or of the draft for none.
 * @param {?string} savedViewId
 */
export const viewKeyOf = (savedViewId) => savedViewId || DRAFT_VIEW;

/**
 * The analysis-cache key of one widget's analysis. A saved view's analysis
 * is run for one project's trace, and two views can reuse a widget id with
 * different prompts, so all four identify it.
 * @param {{ viewId: ?string, projectId: ?string, traceId: ?string }} scope
 * @param {string} widgetId
 */
export const analysisKey = ({ viewId, projectId, traceId }, widgetId) =>
  [viewId, projectId, traceId, widgetId].map((part) => part ?? "").join("::");
