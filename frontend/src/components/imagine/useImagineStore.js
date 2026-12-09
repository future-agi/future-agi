import { create } from "src/utils/zustand";

// One analysis per saved view, trace and widget: two saved views can ask
// different questions of the same widget id on the same trace.
export const analysisKey = (savedViewId, traceId, widgetId) =>
  `${savedViewId}::${traceId}::${widgetId}`;

const useImagineStore = create((set, get) => ({
  isLoading: false,
  conversationId: null,
  // Bumped by reset() so an open unsaved Imagine tab starts a new, empty draft.
  // Each tab keeps its own widgets; see ImagineTab.
  draftId: 0,
  // A copy of the unsaved draft's widgets ({ draftId, widgets }), so the same
  // draft gets them back when its host unmounts and remounts the tab (while
  // it shows a loading state, say). reset() drops it.
  draft: null,

  // Analysis cache: { "savedViewId::traceId::widgetId": { content, timestamp } }
  analysisCache: {},

  setConversationId: (conversationId) => set({ conversationId }),

  setLoading: (isLoading) => set({ isLoading }),

  keepDraft: (draftId, widgets) => set({ draft: { draftId, widgets } }),

  getDraft: (draftId) => {
    const { draft } = get();
    return draft?.draftId === draftId ? draft.widgets : null;
  },

  // Analysis cache methods
  getAnalysis: (savedViewId, traceId, widgetId) => {
    const key = analysisKey(savedViewId, traceId, widgetId);
    return get().analysisCache[key]?.content || null;
  },

  setAnalysis: (savedViewId, traceId, widgetId, content) =>
    set((s) => {
      const key = analysisKey(savedViewId, traceId, widgetId);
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
    set((s) => ({
      isLoading: false,
      conversationId: null,
      analysisCache: {},
      draftId: s.draftId + 1,
      draft: null,
    })),
}));

export default useImagineStore;
