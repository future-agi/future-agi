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
  // Per-drawer and per-project Falcon conversation IDs, keyed by
  // `${projectId}::${viewKey}::${drawerToken}` so concurrent drawers and
  // different projects never share one conversation thread.
  conversationsByKey: {},
  // Bumped by reset() so an open unsaved Imagine tab starts a new, empty draft.
  // Each tab keeps its own widgets; see ImagineTab.
  draftId: 0,
  // A copy of the unsaved draft's widgets ({ draftId, projectId, traceId, widgets }),
  // scoped to the trace and project that authored it so a host remount restores
  // the same drawer's draft without leaking across traces or projects. reset() drops it.
  draft: null,
  // The last request each view's chat sent ({ conversationId, traceId,
  // projectId, owner }), by view key. Kept here, not in the chat panel, so a reply
  // the server replays after the chat is hidden and shown again still gets
  // the trace and project that asked for it. reset() drops them.
  requests: {},
  // Active tab owner per view key ({ token, mounted }). Each mounting drawer
  // receives a fresh unique token and never inherits a released token from an
  // unmounted drawer. reset() drops them.
  viewOwners: {},

  // Analysis cache: { "savedViewId::traceId::widgetId": { content, timestamp } }
  analysisCache: {},

  getConversationId: (scopeKey) => {
    if (!scopeKey) return get().conversationId;
    const byKey = get().conversationsByKey;
    return Object.prototype.hasOwnProperty.call(byKey, scopeKey)
      ? byKey[scopeKey]
      : null;
  },

  setConversationId: (conversationId, scopeKey) =>
    set((s) =>
      scopeKey
        ? {
            conversationId,
            conversationsByKey: {
              ...s.conversationsByKey,
              [scopeKey]: conversationId,
            },
          }
        : { conversationId },
    ),

  setLoading: (isLoading) => set({ isLoading }),

  keepDraft: (draftId, widgets, scope = {}) =>
    set({
      draft: {
        draftId,
        projectId: scope.projectId ?? null,
        traceId: scope.traceId ?? null,
        widgets,
      },
    }),

  getDraft: (draftId, scope = {}) => {
    const { draft } = get();
    if (!draft || draft.draftId !== draftId) return null;
    if (
      scope.projectId !== undefined &&
      draft.projectId !== (scope.projectId ?? null)
    ) {
      return null;
    }
    if (
      scope.traceId !== undefined &&
      draft.traceId !== (scope.traceId ?? null)
    ) {
      return null;
    }
    return draft.widgets;
  },

  getRequest: (viewKey) => get().requests[viewKey] ?? null,

  setRequest: (viewKey, request) =>
    set((s) => ({ requests: { ...s.requests, [viewKey]: request } })),

  // Each mounting drawer receives its own fresh owner token; a released token
  // is never handed to the next drawer that mounts.
  claimViewOwner: (viewKey) => {
    const token = newOwnerToken(viewKey);
    const owner = get().viewOwners[viewKey];
    if (!owner?.mounted) {
      set((s) => ({
        viewOwners: { ...s.viewOwners, [viewKey]: { token, mounted: true } },
      }));
    }
    return token;
  },

  // Releasing a view owner clears it rather than passing the token to the next
  // drawer that mounts.
  releaseViewOwner: (viewKey, token) =>
    set((s) => {
      const owner = s.viewOwners[viewKey];
      if (owner?.token !== token) return {};
      const next = { ...s.viewOwners };
      delete next[viewKey];
      return { viewOwners: next };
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
      conversationsByKey: {},
      analysisCache: {},
      draftId: s.draftId + 1,
      draft: null,
      requests: {},
      viewOwners: {},
    })),
}));

export default useImagineStore;
