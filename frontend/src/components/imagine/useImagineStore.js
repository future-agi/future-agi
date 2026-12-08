import { create } from "src/utils/zustand";
import { DRAFT_VIEW, analysisKey, viewKeyOf } from "./imagineViews";

const upsertWidget = (widgets, widget) => {
  const idx = widgets.findIndex((w) => w.id === widget.id);
  if (idx < 0) return [...widgets, widget];
  const next = [...widgets];
  next[idx] = widget;
  return next;
};

// A view's widgets after a Falcon `widget_render` event.
function renderedWidgets(widgets, data) {
  const action = data?.action || "add";
  const widget = data?.widget;
  if (action === "add" && widget) return upsertWidget(widgets, widget);
  if (action === "update" && widget) {
    return widgets.map((w) => (w.id === widget.id ? { ...w, ...widget } : w));
  }
  if (action === "replace_all") {
    return data.widgets || (widget ? [widget] : []);
  }
  if (action === "remove" && widget?.id) {
    return widgets.filter((w) => w.id !== widget.id);
  }
  if (widget) return upsertWidget(widgets, widget);
  return widgets;
}

const useImagineStore = create((set, get) => ({
  // Each view's own widgets, { [viewKey]: widgets } (see imagineViews.js).
  viewWidgets: {},
  isLoading: false,
  // The Falcon conversation of the view opened last, and that view's key.
  conversationId: null,
  conversationViewKey: null,

  // Analysis cache: { [analysisKey]: { content, timestamp } }, so each saved
  // view gets its own analysis of each trace.
  analysisCache: {},

  // Draft view only: { widgetId: { projectId, traceId, content } }, the
  // project and trace of the request Falcon returned each analysis content
  // for, so it is shown on no other. Kept apart from the widgets so it is
  // never saved with the view.
  contentOrigins: {},

  setViewWidgets: (viewKey, widgets) =>
    set((s) => ({ viewWidgets: { ...s.viewWidgets, [viewKey]: widgets } })),

  /**
   * Apply a Falcon `widget_render` event to the view its request was sent
   * from. `origin` ({ projectId, traceId, viewId }) is that request's, taken
   * when it was sent. Without one the event belongs to no known view and is
   * dropped.
   */
  applyWidgetRender: (data, origin) =>
    set((s) => {
      if (!origin) return s;
      const viewKey = viewKeyOf(origin.viewId);
      const viewWidgets = {
        ...s.viewWidgets,
        [viewKey]: renderedWidgets(s.viewWidgets[viewKey] ?? [], data),
      };
      if (viewKey !== DRAFT_VIEW) return { viewWidgets };

      const contentOrigins = { ...s.contentOrigins };
      const sent = data?.widgets || (data?.widget ? [data.widget] : []);
      sent.forEach((w) => {
        if (!w?.id) return;
        if (data.action === "remove") {
          delete contentOrigins[w.id];
          return;
        }
        const content = w.config?.content;
        if (!content) return;
        contentOrigins[w.id] = {
          projectId: origin.projectId ?? null,
          traceId: origin.traceId ?? null,
          content,
        };
      });
      return { viewWidgets, contentOrigins };
    }),

  setConversationId: (conversationId) => set({ conversationId }),

  // Make `conversationId` (null for none) the conversation of the view opened.
  openViewConversation: (viewKey, conversationId) =>
    set({ conversationViewKey: viewKey, conversationId }),

  setLoading: (isLoading) => set({ isLoading }),

  // Analysis cache methods. `scope` is { viewId, projectId, traceId }.
  getAnalysis: (scope, widgetId) =>
    get().analysisCache[analysisKey(scope, widgetId)]?.content || null,

  setAnalysis: (scope, widgetId, content) =>
    set((s) => {
      const key = analysisKey(scope, widgetId);
      if (content === null) {
        // Clear cache entry (for rerun)
        const next = { ...s.analysisCache };
        delete next[key];
        return { analysisCache: next };
      }
      return {
        analysisCache: {
          ...s.analysisCache,
          [key]: { content, timestamp: Date.now() },
        },
      };
    }),

  reset: () =>
    set({
      viewWidgets: {},
      isLoading: false,
      conversationId: null,
      conversationViewKey: null,
      analysisCache: {},
      contentOrigins: {},
    }),
}));

export default useImagineStore;
