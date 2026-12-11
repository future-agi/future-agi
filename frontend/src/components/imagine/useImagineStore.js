import { create } from "src/utils/zustand";

// Matches the WidgetPosition defaults of the render_widget tool.
const DEFAULT_WIDGET_POSITION = { row: 0, col: 0, colSpan: 6, rowSpan: 1 };

// A widget after a Falcon update; each tab applies it to its own widgets (see
// ImagineTab). An update changes only the fields it carries, so an absent
// position keeps the stored one and a null position clears it. A position
// update merges per key: the keys it does not send keep their stored values,
// or take the tool's defaults when no position is stored.
export const mergeWidgetUpdate = (widget, updates) => {
  const next = { ...widget, ...updates };
  if (updates.position) {
    next.position = {
      ...(widget.position ?? DEFAULT_WIDGET_POSITION),
      ...updates.position,
    };
  }
  return next;
};

// One analysis per saved view, trace and widget: two saved views can ask
// different questions of the same widget id on the same trace.
export const analysisKey = (savedViewId, traceId, widgetId) =>
  `${savedViewId}::${traceId}::${widgetId}`;

let ownerCount = 0;
const newOwnerToken = (viewKey) => {
  ownerCount += 1;
  return `${viewKey}#${ownerCount}`;
};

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
  // The last request each view's chat sent ({ conversationId, traceId,
  // projectId }), by view key. Kept here, not in the chat panel, so a reply
  // the server replays after the chat is hidden and shown again still gets
  // the trace and project that asked for it. reset() drops them.
  requests: {},
  // The tab whose chat owns each view's requests ({ token, mounted }), by view
  // key. A request records its tab's token, and only that tab applies the
  // reply. A tab that remounts takes its token back, so a reply replayed to
  // it is still its own; a second tab showing the same view at the same time
  // gets a token of its own, so neither applies the other's replies.
  // reset() drops them.
  viewOwners: {},

  // Analysis cache: { "savedViewId::traceId::widgetId": { content, timestamp } }
  analysisCache: {},

  setConversationId: (conversationId) => set({ conversationId }),

  setLoading: (isLoading) => set({ isLoading }),

  keepDraft: (draftId, widgets) => set({ draft: { draftId, widgets } }),

  getDraft: (draftId) => {
    const { draft } = get();
    return draft?.draftId === draftId ? draft.widgets : null;
  },

  getRequest: (viewKey) => get().requests[viewKey] ?? null,

  setRequest: (viewKey, request) =>
    set((s) => ({ requests: { ...s.requests, [viewKey]: request } })),

  // A mounting tab's token for its view's requests; see viewOwners.
  claimViewOwner: (viewKey) => {
    const owner = get().viewOwners[viewKey];
    if (owner?.mounted) return newOwnerToken(viewKey);
    const token = owner?.token ?? newOwnerToken(viewKey);
    set((s) => ({
      viewOwners: { ...s.viewOwners, [viewKey]: { token, mounted: true } },
    }));
    return token;
  },

  // An unmounting tab leaves its token for the tab that mounts next.
  releaseViewOwner: (viewKey, token) =>
    set((s) => {
      const owner = s.viewOwners[viewKey];
      if (owner?.token !== token) return {};
      return {
        viewOwners: { ...s.viewOwners, [viewKey]: { token, mounted: false } },
      };
    }),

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
      requests: {},
      viewOwners: {},
    })),
}));

export default useImagineStore;
