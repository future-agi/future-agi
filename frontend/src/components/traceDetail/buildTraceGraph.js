/**
 * Build agent graph from a span tree.
 *
 * Two strategies:
 * 1. **Explicit**: If any span carries `graph.node.id` in its
 *    span_attributes, group by that ID and derive edges from
 *    `graph.node.parent_id`.
 * 2. **Inferred nodes**: Group spans by `(observation_type, name)` and derive
 *    edges only from the authoritative span-parent relation.
 *
 * Returns: { nodes: [...], edges: [...] } ready for AgentGraph/React Flow.
 */

import { getOwnEvalScores } from "./evalScores";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function getSpan(entry) {
  return entry?.observation_span || {};
}

/** Flatten span tree into a list of { span, entry, depth, parentSpanId } */
function flattenTree(entries, depth = 0, parentSpanId = null) {
  const result = [];
  if (!entries) return result;
  for (const entry of entries) {
    const span = getSpan(entry);
    result.push({ span, entry, depth, parentSpanId });
    if (entry.children?.length) {
      result.push(...flattenTree(entry.children, depth + 1, span.id));
    }
  }
  return result;
}

function normalizeGraphNodeId(value) {
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed || null;
  }
  if (typeof value === "number" && Number.isFinite(value)) {
    return String(value);
  }
  return null;
}

/** Get graph.node.id from span attributes (supports multiple key formats) */
function getGraphNodeId(span) {
  const attrs = span?.span_attributes || span?.eval_attributes || {};
  return (
    normalizeGraphNodeId(attrs["graph.node.id"]) ||
    normalizeGraphNodeId(attrs["graph_node_id"]) ||
    normalizeGraphNodeId(attrs["graphNodeId"]) ||
    null
  );
}

/** Get graph.node.parent_id from span attributes */
function getGraphNodeParentId(span) {
  const attrs = span?.span_attributes || span?.eval_attributes || {};
  return (
    normalizeGraphNodeId(attrs["graph.node.parent_id"]) ||
    normalizeGraphNodeId(attrs["graph_node_parent_id"]) ||
    normalizeGraphNodeId(attrs["graphNodeParentId"]) ||
    null
  );
}

/** Get graph.node.name (display name) from span attributes */
function getGraphNodeName(span) {
  const attrs = span?.span_attributes || span?.eval_attributes || {};
  return (
    attrs["graph.node.name"] ||
    attrs["graph.node.display_name"] ||
    attrs["graph_node_name"] ||
    null
  );
}

function numericSpanMetric(value) {
  return Number.isFinite(value) && value >= 0 ? value : 0;
}

function createRecordedEdge(source, target) {
  return {
    source,
    target,
    transition_count: 0,
    _total_latency_ms: 0,
    total_tokens: 0,
    total_cost: 0,
    error_count: 0,
    trace_count: 1,
    is_self_loop: source === target,
  };
}

function addTargetSpanMetrics(edge, span) {
  edge.transition_count += 1;
  edge._total_latency_ms += numericSpanMetric(span?.latency_ms);
  edge.total_tokens += numericSpanMetric(span?.total_tokens);
  edge.total_cost += numericSpanMetric(span?.cost);
  if (span?.status === "ERROR") edge.error_count += 1;
}

function finalizeRecordedEdges(edges) {
  return edges.map(({ _total_latency_ms: latencyTotal, ...edge }) => ({
    ...edge,
    avg_latency_ms:
      edge.transition_count > 0
        ? Math.round(latencyTotal / edge.transition_count)
        : 0,
  }));
}

/** Collapse the recorded span-parent relation into graph-node edges. */
function buildRecordedHierarchyEdges(flatSpans, nodeIdForItem) {
  const nodeIdBySpanId = new Map();
  flatSpans.forEach((item) => {
    const spanId = item.span?.id;
    const nodeId = nodeIdForItem(item);
    if (spanId && nodeId) nodeIdBySpanId.set(spanId, nodeId);
  });

  const edgeMap = new Map();
  flatSpans.forEach((item) => {
    const source = nodeIdBySpanId.get(item.parentSpanId);
    const target = nodeIdForItem(item);
    if (!source || !target) return;

    const key = `${source}->${target}`;
    const edge = edgeMap.get(key) || createRecordedEdge(source, target);
    addTargetSpanMetrics(edge, item.span);
    edgeMap.set(key, edge);
  });

  return finalizeRecordedEdges(Array.from(edgeMap.values()));
}

// ---------------------------------------------------------------------------
// Strategy 1: Explicit graph attributes
// ---------------------------------------------------------------------------

function buildExplicitGraph(flatSpans) {
  const nodeMap = {}; // graphNodeId -> node data
  const edgeMap = {}; // "source->target" -> { source, target, count }
  const nodeToSpanIds = {}; // graphNodeId -> [spanId1, spanId2, ...]

  for (const item of flatSpans) {
    const { span } = item;
    const nodeId = getGraphNodeId(span);
    if (!nodeId) continue;

    const displayName = getGraphNodeName(span) || span.name || nodeId;
    const type = span.observation_type || "unknown";

    if (!nodeMap[nodeId]) {
      nodeMap[nodeId] = {
        id: nodeId,
        name: displayName,
        type,
        span_count: 0,
        _total_latency_ms: 0,
        total_tokens: 0,
        total_cost: 0,
        error_count: 0,
        trace_count: 1,
        evals: [],
        annotations: [],
      };
    }

    const node = nodeMap[nodeId];
    node.span_count += 1;
    if (!nodeToSpanIds[nodeId]) nodeToSpanIds[nodeId] = [];
    if (span.id) nodeToSpanIds[nodeId].push(span.id);
    node._total_latency_ms += span.latency_ms || 0;
    node.total_tokens += span.total_tokens || 0;
    node.total_cost += span.cost || 0;
    if (span.status === "ERROR") node.error_count += 1;
    if (
      item.entry?._filterMatch === true ||
      item.entry?._filterMatch === undefined
    ) {
      node._hasMatch = true;
    }
    // Collect evals and annotations
    const entryEvals = getOwnEvalScores(item.entry);
    const entryAnnotations = item.entry?.annotations || [];
    if (entryEvals.length) node.evals.push(...entryEvals);
    if (entryAnnotations.length) node.annotations.push(...entryAnnotations);

    // Derive edge from graph.node.parent_id
    const parentNodeId = getGraphNodeParentId(span);
    if (parentNodeId && parentNodeId !== nodeId) {
      const edgeKey = `${parentNodeId}->${nodeId}`;
      if (!edgeMap[edgeKey]) {
        edgeMap[edgeKey] = createRecordedEdge(parentNodeId, nodeId);
      }
      addTargetSpanMetrics(edgeMap[edgeKey], span);
    } else if (parentNodeId === nodeId) {
      // Self-loop
      const edgeKey = `${nodeId}->${nodeId}`;
      if (!edgeMap[edgeKey]) {
        edgeMap[edgeKey] = createRecordedEdge(nodeId, nodeId);
      }
      addTargetSpanMetrics(edgeMap[edgeKey], span);
    }
  }

  // Compute averages
  const nodes = Object.values(nodeMap).map(
    ({ _total_latency_ms: latencyTotal, ...node }) => ({
      ...node,
      avg_latency_ms:
        node.span_count > 0 ? Math.round(latencyTotal / node.span_count) : 0,
    }),
  );

  const validEdges = Object.values(edgeMap).filter(
    (edge) => Boolean(nodeMap[edge.source]) && Boolean(nodeMap[edge.target]),
  );

  return {
    nodes,
    edges: finalizeRecordedEdges(validEdges),
    // graph.node.parent_id is topology, not chronological execution order.
    path_edges: [],
    nodeToSpanIds,
  };
}

// ---------------------------------------------------------------------------
// Strategy 2: Inferred nodes with recorded span hierarchy
// ---------------------------------------------------------------------------

/** Group key for a span: "type:name" */
function spanGroupKey(span) {
  const type = span.observation_type || "unknown";
  const name = span.name || "unnamed";
  return `${type}:${name}`;
}

function buildInferredGraph(flatSpans) {
  // Group by spanGroupKey, aggregating metrics
  const nodeMap = {}; // groupKey -> node data
  const nodeToSpanIds = {}; // groupKey -> [spanId1, spanId2, ...]

  for (const item of flatSpans) {
    const key = spanGroupKey(item.span);
    const type = item.span.observation_type || "unknown";
    const name = item.span.name || "unnamed";

    if (!nodeMap[key]) {
      nodeMap[key] = {
        id: key,
        name,
        type,
        span_count: 0,
        _total_latency_ms: 0,
        total_tokens: 0,
        total_cost: 0,
        error_count: 0,
        trace_count: 1,
        evals: [],
        annotations: [],
      };
    }

    const node = nodeMap[key];
    node.span_count += 1;
    if (!nodeToSpanIds[key]) nodeToSpanIds[key] = [];
    if (item.span.id) nodeToSpanIds[key].push(item.span.id);
    node._total_latency_ms += item.span.latency_ms || 0;
    node.total_tokens += item.span.total_tokens || 0;
    node.total_cost += item.span.cost || 0;
    if (item.span.status === "ERROR") node.error_count += 1;
    // Track if any span in this node group matched the filter
    if (
      item.entry?._filterMatch === true ||
      item.entry?._filterMatch === undefined
    ) {
      node._hasMatch = true;
    }
    const entryEvals = getOwnEvalScores(item.entry);
    const entryAnnotations = item.entry?.annotations || [];
    if (entryEvals.length) node.evals.push(...entryEvals);
    if (entryAnnotations.length) node.annotations.push(...entryAnnotations);
  }

  // Compute averages
  const nodes = Object.values(nodeMap).map(
    ({ _total_latency_ms: latencyTotal, ...node }) => ({
      ...node,
      avg_latency_ms:
        node.span_count > 0 ? Math.round(latencyTotal / node.span_count) : 0,
    }),
  );

  return {
    nodes,
    edges: buildRecordedHierarchyEdges(flatSpans, (item) =>
      spanGroupKey(item.span),
    ),
    // Parent/child hierarchy plus timestamps is a partial order. It cannot
    // prove one chronological path through concurrent or sibling spans.
    path_edges: [],
    nodeToSpanIds,
  };
}

// ---------------------------------------------------------------------------
// Main entry point
// ---------------------------------------------------------------------------

/**
 * Build agent graph from span tree.
 *
 * @param {Array} spanTree — The span tree from the trace detail API
 *   (each entry: { observation_span: {...}, children: [...] })
 * @returns {{ nodes: Array, edges: Array }} — Graph data for AgentGraph
 */
/**
 * Add Start/End sentinel nodes and connect them to root/leaf nodes.
 */
function addSentinels(graph) {
  if (!graph.nodes.length) return graph;

  const startNode = {
    id: "__start__",
    name: "Start",
    type: "start",
    span_count: 0,
    avg_latency_ms: 0,
    total_tokens: 0,
    total_cost: 0,
    error_count: 0,
    trace_count: 1,
  };

  const endNode = {
    id: "__end__",
    name: "End",
    type: "end",
    span_count: 0,
    avg_latency_ms: 0,
    total_tokens: 0,
    total_cost: 0,
    error_count: 0,
    trace_count: 1,
  };

  // Find root nodes (never appear as edge target)
  const targets = new Set(graph.edges.map((e) => e.target));
  const roots = graph.nodes.filter((n) => !targets.has(n.id));

  // Find leaf nodes (never appear as edge source)
  const sources = new Set(graph.edges.map((e) => e.source));
  const leaves = graph.nodes.filter((n) => !sources.has(n.id));

  // If no roots found (all nodes are in cycles), connect Start to the first node
  const rootIds = roots.length > 0 ? roots : [graph.nodes[0]];
  const leafIds =
    leaves.length > 0 ? leaves : [graph.nodes[graph.nodes.length - 1]];

  const newEdges = [
    ...rootIds.map((n) => ({
      source: "__start__",
      target: n.id,
      transition_count: 1,
      avg_latency_ms: 0,
      total_tokens: 0,
      total_cost: 0,
      error_count: 0,
      trace_count: 1,
      is_self_loop: false,
    })),
    ...leafIds.map((n) => ({
      source: n.id,
      target: "__end__",
      transition_count: 1,
      avg_latency_ms: 0,
      total_tokens: 0,
      total_cost: 0,
      error_count: 0,
      trace_count: 1,
      is_self_loop: false,
    })),
  ];

  return {
    nodes: [startNode, ...graph.nodes, endNode],
    edges: [...graph.edges, ...newEdges],
    path_edges: graph.path_edges,
    nodeToSpanIds: graph.nodeToSpanIds || {},
  };
}

export function buildTraceGraph(spanTree) {
  if (!Array.isArray(spanTree)) {
    throw new Error("Trace graph requires a span-tree array");
  }
  if (spanTree.length === 0) {
    return { nodes: [], edges: [], path_edges: [], nodeToSpanIds: {} };
  }

  const flatSpans = flattenTree(spanTree);

  // Check if any span has explicit graph.node.id attributes
  const hasExplicitGraph = flatSpans.some((item) => getGraphNodeId(item.span));

  let graph;
  if (hasExplicitGraph) {
    graph = buildExplicitGraph(flatSpans);
  } else {
    graph = buildInferredGraph(flatSpans);
  }

  // Add Start/End sentinel nodes
  graph = addSentinels(graph);

  return graph;
}

// ---------------------------------------------------------------------------
// Observed order (TH-11549)
// ---------------------------------------------------------------------------

const OBSERVED_TIMESTAMP_PATTERN =
  /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}(?::?\d{2})?)?$/i;

/** Normalise a matched zone suffix to "Z" or "+HH:MM" / "-HH:MM". */
function normalizeObservedZone(zone) {
  if (!zone) return "Z";
  if (zone.toUpperCase() === "Z") return "Z";
  const sign = zone[0];
  const digits = zone.slice(1).replace(":", "");
  const hours = digits.slice(0, 2);
  const minutes = digits.length > 2 ? digits.slice(2, 4) : "00";
  return `${sign}${hours}:${minutes}`;
}

/**
 * Parse an ISO-like timestamp string into epoch microseconds.
 * Date.parse keeps milliseconds only, so the fraction is parsed separately.
 * Fraction digits past 6 are truncated. A missing zone is read as UTC.
 */
function toEpochMicros(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  const match = OBSERVED_TIMESTAMP_PATTERN.exec(trimmed);
  if (!match) return null;
  const [, date, time, fraction, zone] = match;
  const ms = Date.parse(`${date}T${time}${normalizeObservedZone(zone)}`);
  if (!Number.isFinite(ms)) return null;
  const micros = fraction ? Number(fraction.slice(0, 6).padEnd(6, "0")) : 0;
  return ms * 1000 + micros;
}

/** Start/end in epoch microseconds; a missing end falls back to latency_ms. */
function observedTiming(span) {
  const start = toEpochMicros(span?.start_time);
  if (start === null) return { start: null, end: null };
  let end = toEpochMicros(span?.end_time);
  if (
    end === null &&
    Number.isFinite(span?.latency_ms) &&
    span.latency_ms >= 0
  ) {
    end = start + Math.round(span.latency_ms * 1000);
  }
  return { start, end };
}

/** Start ascending (null starts last), then span id by code unit. */
function compareObserved(a, b) {
  if (a.start !== b.start) {
    if (a.start === null) return 1;
    if (b.start === null) return -1;
    return a.start - b.start;
  }
  if (a.spanId < b.spanId) return -1;
  if (a.spanId > b.spanId) return 1;
  return 0;
}

/**
 * Collect sibling groups by parent ENTRY identity, in pre-order: the
 * top-level array is one group, then each entry's children array is its own
 * group. Span ids are never used to group, so the children of two id-less
 * parents stay apart, and the children of a null-id span never join the top
 * level. Children are walked with the same rule as flattenTree.
 */
function collectSiblingGroups(entries, groups = []) {
  if (!entries) return groups;
  groups.push(entries);
  for (const entry of entries) {
    if (entry?.children?.length) collectSiblingGroups(entry.children, groups);
  }
  return groups;
}

/**
 * Per-trace observed sibling order (TH-11549); must match backend TH-11498.
 *
 * Siblings are the children of one parent entry in the span tree (the
 * top-level array is its own group); grouping is by entry identity, not by
 * parent span id, so id-less or null-id parents never merge groups. Within a
 * group, children keyed with the same node-key function as buildTraceGraph
 * are ordered by (start_time, span id); in explicit mode, spans without
 * graph.node.id are dropped before adjacency. An edge links child i to child
 * i+1 only when end(i) <= start(i+1); overlapping or untimed pairs get no
 * edge. Edges never cross tree levels.
 *
 * @param {Array} spanTree — The same span tree passed to buildTraceGraph
 * @returns {Array<{ source: string, target: string, transition_count: number,
 *   trace_count: 1, is_self_loop: boolean,
 *   ordering_basis: "observed_start_order" }>}
 */
export function buildObservedOrderEdges(spanTree) {
  if (!Array.isArray(spanTree)) {
    throw new Error("Trace graph requires a span-tree array");
  }

  const flatSpans = flattenTree(spanTree);
  const hasExplicitGraph = flatSpans.some((item) => getGraphNodeId(item.span));
  const nodeIdForItem = hasExplicitGraph
    ? (item) => getGraphNodeId(item.span)
    : (item) => spanGroupKey(item.span);

  // One group per parent entry (see collectSiblingGroups). Unkeyed spans are
  // dropped here, before adjacency; their own children still form a group.
  const groups = collectSiblingGroups(spanTree).map((entries) => {
    const group = [];
    for (const entry of entries) {
      const span = getSpan(entry);
      const key = nodeIdForItem({ span, entry });
      if (!key) continue;
      group.push({
        key,
        spanId: String(span.id ?? ""),
        ...observedTiming(span),
      });
    }
    return group;
  });

  const edgeMap = new Map();
  groups.forEach((group) => {
    group.sort(compareObserved);
    for (let i = 0; i < group.length - 1; i += 1) {
      const prev = group[i];
      const next = group[i + 1];
      if (
        prev.start === null ||
        prev.end === null ||
        next.start === null ||
        prev.end > next.start
      ) {
        continue;
      }
      const edgeKey = JSON.stringify([prev.key, next.key]);
      let edge = edgeMap.get(edgeKey);
      if (!edge) {
        edge = {
          source: prev.key,
          target: next.key,
          transition_count: 0,
          trace_count: 1,
          is_self_loop: prev.key === next.key,
          ordering_basis: "observed_start_order",
        };
        edgeMap.set(edgeKey, edge);
      }
      edge.transition_count += 1;
    }
  });

  return Array.from(edgeMap.values());
}
