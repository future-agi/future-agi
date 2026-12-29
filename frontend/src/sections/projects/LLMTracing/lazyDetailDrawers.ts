import lazyWithRetry from "src/utils/lazyWithRetry";

// The trace and span detail drawers (span detail, graphs, annotation and
// dataset drawers, code highlighting) are not part of the list's first paint.
// The grids mount them the first time a row opens, and fetch them early when
// the pointer or keyboard focus enters a grid.
export const LazyTraceDetailDrawer = lazyWithRetry(
  () => import("./LLMTracingTraceDetailDrawer"),
);

export const LazySpanDetailDrawer = lazyWithRetry(
  () => import("./LLMTracingSpanDetailDrawer"),
);
