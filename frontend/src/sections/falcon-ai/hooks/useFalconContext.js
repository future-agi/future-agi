import { useLocation } from "react-router-dom";
import { useMemo } from "react";

// Maps URL prefixes to context domains
const PAGE_CONTEXT_MAP = [
  { prefix: "/dashboard/data/", page: "datasets", entity: "dataset" },
  { prefix: "/dashboard/data", page: "datasets" },
  // Experiment and compare pages before the dataset prefix (§3.13).
  {
    prefix: "/dashboard/develop/experiment/",
    page: "experiments",
    entity: "experiment",
  },
  {
    pattern: /^\/dashboard\/develop\/([^/]+)\/compare(\/|$)/,
    page: "experiments",
    entity: "dataset",
  },
  { prefix: "/dashboard/develop/", page: "datasets", entity: "dataset" },
  { prefix: "/dashboard/develop", page: "datasets" },
  { prefix: "/dashboard/workbench/", page: "prompts", entity: "prompt" },
  { prefix: "/dashboard/workbench", page: "prompts" },
  {
    prefix: "/dashboard/evaluations/",
    page: "evaluations",
    entity: "evaluation",
  },
  { prefix: "/dashboard/evaluations", page: "evaluations" },
  { prefix: "/dashboard/observe/", page: "tracing", entity: "trace" },
  { prefix: "/dashboard/observe", page: "tracing" },
  {
    prefix: "/dashboard/experiments/",
    page: "experiments",
    entity: "experiment",
  },
  { prefix: "/dashboard/experiments", page: "experiments" },
  {
    prefix: "/dashboard/simulate/agent-definitions/",
    page: "agents",
    entity: "agent",
  },
  {
    prefix: "/dashboard/simulate/scenarios/",
    page: "agents",
    entity: "scenario",
  },
  { prefix: "/dashboard/simulate/test/", page: "agents", entity: "test_run" },
  { prefix: "/dashboard/simulate", page: "agents" },
  {
    prefix: "/dashboard/knowledge/",
    page: "datasets",
    entity: "knowledge_base",
  },
  { prefix: "/dashboard/knowledge", page: "datasets" },
  {
    prefix: "/dashboard/annotations/queues/",
    page: "annotation_queues",
    entity: "annotation_queue",
  },
  { prefix: "/dashboard/annotations/queues", page: "annotation_queues" },
  { prefix: "/dashboard/annotations/labels", page: "annotation_labels" },
  { prefix: "/dashboard/annotations", page: "annotations" },
  { prefix: "/dashboard/alerts", page: "tracing" },
  { prefix: "/dashboard/users", page: "admin" },
  { prefix: "/dashboard/keys", page: "admin" },
  { prefix: "/dashboard/settings", page: "settings" },
  { prefix: "/dashboard/gateway", page: "gateway" },
  { prefix: "/dashboard/error-feed", page: "tracing" },
  { prefix: "/dashboard/tasks", page: "tracing" },
];

/**
 * Extracts entity ID from URL path.
 * E.g., "/dashboard/data/abc-123" → "abc-123"
 *        "/dashboard/data/abc-123/rows" → "abc-123"
 */
function extractEntityId(pathname, prefix) {
  const rest = pathname.slice(prefix.length);
  if (!rest) return null;
  // Take the first path segment after the prefix
  const segment = rest.split("/")[0];
  // Validate it looks like a UUID or ID (not a sub-route keyword)
  const keywords = ["list", "create", "new", "edit", "settings", "config"];
  if (keywords.includes(segment.toLowerCase())) return null;
  return segment || null;
}

function parseParam(params, key) {
  try {
    return JSON.parse(params.get(key));
  } catch {
    return null;
  }
}

const isoTime = (value) => {
  const date = new Date(typeof value === "string" ? value : NaN);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
};

/**
 * What the page shows, read from its address: the open project, trace, span or
 * session, the tab, the filters and the time range. Falcon's server checks
 * every value again, because anybody can send a link.
 */
export function readFalconView(pathname, search) {
  const params = new URLSearchParams(search);
  const view = {};

  const [, area, projectId, kind, itemId] = pathname.split("/").filter(Boolean);
  if (area === "observe" && projectId) {
    view.project_id = projectId;
    if (kind === "trace" && itemId) view.trace_id = itemId;
    if (kind === "session" && itemId) view.session_id = itemId;
  }
  const drawer =
    parseParam(params, "spanDetailDrawerOpen") ??
    parseParam(params, "traceDetailDrawerOpen");
  if (drawer?.traceId) view.trace_id = drawer.traceId;
  if (drawer?.spanId) view.span_id = drawer.spanId;
  if (drawer?.projectId && !view.project_id) view.project_id = drawer.projectId;

  // A saved view keeps its own ID in `tab`; the list it shows is `selectedTab`.
  const tab = params.get("tab");
  const shown =
    !tab || tab.startsWith("view-") ? params.get("selectedTab") : tab;
  if (shown) view.tab = shown;

  let list = "primaryTrace";
  if (shown === "spans" || params.get("selectedTab") === "spans") {
    list = "primarySpan";
  } else if (shown === "sessions" || pathname.endsWith("/sessions")) {
    list = "session";
  } else if (shown === "users" || pathname.endsWith("/users")) {
    list = "user";
  }
  const filters = [`${list}Filter`, "observeLinkFilter"]
    .flatMap((key) => parseParam(params, key) ?? [])
    .filter((filter) => filter?.column_id)
    .slice(0, 20)
    .map(({ column_id: column, filter_config: config }) => ({
      column,
      operator: config?.filter_op,
      value: config?.filter_value,
    }));
  if (filters.length) view.filters = filters;

  const [start, end] = [
    parseParam(params, `${list}DateFilter`)?.dateFilter ?? [],
  ]
    .flat()
    .map(isoTime);
  if (start && end) view.time_range = { start, end };

  return Object.keys(view).length ? view : undefined;
}

/**
 * Adds `view` to a page context. It is read when a message is sent, not when the
 * page renders: the trace drawer writes the address without telling the router.
 */
function withView(context, pathname, search) {
  return Object.defineProperty(context, "view", {
    enumerable: true,
    get: () =>
      readFalconView(
        pathname,
        window.location.pathname === pathname ? window.location.search : search,
      ),
  });
}

export function useFalconContext() {
  const { pathname, search } = useLocation();
  const context = usePageContext(pathname);

  return useMemo(
    () => withView({ ...context }, pathname, search),
    [context, pathname, search],
  );
}

function usePageContext(pathname) {
  return useMemo(() => {
    for (const mapping of PAGE_CONTEXT_MAP) {
      if (mapping.pattern) {
        const match = mapping.pattern.exec(pathname);
        if (!match) continue;
        return {
          page: mapping.page,
          path: pathname,
          entity_type: mapping.entity,
          entity_id: match[1],
        };
      }
      if (pathname.startsWith(mapping.prefix)) {
        const result = {
          page: mapping.page,
          path: pathname,
        };

        // Extract entity ID if this mapping expects one
        if (mapping.entity) {
          const entityId = extractEntityId(pathname, mapping.prefix);
          if (entityId) {
            result.entity_type = mapping.entity;
            result.entity_id = entityId;
          }
        }

        return result;
      }
    }
    return { page: "general", path: pathname };
  }, [pathname]);
}
