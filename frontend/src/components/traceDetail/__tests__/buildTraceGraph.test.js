/* global process */
import { describe, expect, it } from "vitest";
import { TracerTraceAgentGraphResponse } from "src/generated/api-contracts/api.zod";
import { computeSankeyLayout } from "src/sections/projects/LLMTracing/GraphSection/agentPathUtils";
import { buildObservedOrderEdges, buildTraceGraph } from "../buildTraceGraph";

const entry = (id, name, start, end, children = [], attrs = {}) => ({
  observation_span: {
    id,
    name,
    observation_type: "agent",
    start_time: start,
    end_time: end,
    span_attributes: attrs,
  },
  children,
});

// Span-tree entry for the observed-order cases. latency_ms is only written
// when given, so every tree stays plain JSON that the backend can mirror.
const timed = (
  id,
  name,
  start,
  end,
  { children = [], attrs = {}, latency_ms, type = "agent" } = {},
) => ({
  observation_span: {
    id,
    name,
    observation_type: type,
    start_time: start,
    end_time: end,
    span_attributes: attrs,
    ...(latency_ms !== undefined && { latency_ms }),
  },
  children,
});

// The same entry with no `id` key at all on its span (plain JSON, not
// `id: undefined`), for the id-less parent rows.
const idless = (...args) => {
  const built = timed(null, ...args);
  delete built.observation_span.id;
  return built;
};

// "2026-08-06T10:00:<clock>Z"
const ts = (clock) => `2026-08-06T10:00:${clock}Z`;

// A single root spanning the whole trace, so sibling rows do not depend on how
// top-level spans are grouped (confirm-item (a) is pinned by its own row).
const underRoot = (children) => [
  timed("root", "root", ts("00"), ts("59"), { children }),
];

const observed = (source, target, transition_count = 1) => ({
  source,
  target,
  transition_count,
  trace_count: 1,
  is_self_loop: source === target,
  ordering_basis: "observed_start_order",
});

const ABAB_TREE = underRoot([
  timed("a1", "A", ts("01"), ts("02")),
  timed("b1", "B", ts("02"), ts("03")),
  timed("a2", "A", ts("03"), ts("04")),
  timed("b2", "B", ts("04"), ts("05")),
]);

// Runs in its own test under a pinned non-UTC local zone (see below): read as
// local time at +05:30, C would start before A and the edges would change.
const NO_ZONE_CASE = {
  id: "no-zone-reads-as-utc",
  pins: "confirm (d): a timestamp without a zone is UTC",
  tree: underRoot([
    timed("a", "A", ts("00"), "2026-08-06T10:00:01"),
    timed("b", "B", ts("01"), ts("02")),
    timed("c", "C", "2026-08-06T10:00:02", "2026-08-06T10:00:03"),
  ]),
  expected: [observed("agent:A", "agent:B"), observed("agent:B", "agent:C")],
};

/**
 * Shared case table for the per-trace observed sibling order (TH-11549).
 * The backend (TH-11498, observed_order_edges) is meant to mirror these rows:
 * every `tree` is plain JSON in the trace-detail span-tree shape and every
 * `expected` is the exact edge list, in first-occurrence order.
 *
 * `pins` names the agreed rule or the still-to-confirm item (a)-(g) a row
 * fixes, so a backend divergence can be traced to one decision.
 */
const OBSERVED_ORDER_CASES = [
  {
    id: "abab-counts-occurrences",
    pins: "rule 1, rule 5: edge identity is (source, target), first occurrence",
    tree: ABAB_TREE,
    expected: [
      observed("agent:A", "agent:B", 2),
      observed("agent:B", "agent:A"),
    ],
  },
  {
    id: "overlap-is-concurrent",
    pins: "rule 4: overlapping siblings get no edge",
    tree: underRoot([
      timed("a", "A", ts("01"), ts("03")),
      timed("b", "B", ts("02"), ts("04")),
    ]),
    expected: [],
  },
  {
    id: "end-equals-start-is-sequential",
    pins: "rule 4: end(i) <= start(i+1)",
    tree: underRoot([
      timed("a", "A", ts("01"), ts("02")),
      timed("b", "B", ts("02"), ts("03")),
    ]),
    expected: [observed("agent:A", "agent:B")],
  },
  {
    id: "start-tie-breaks-on-span-id",
    pins: "rule 3: equal starts order by span id, not input order",
    tree: underRoot([
      timed("b", "B", ts("01"), ts("01")),
      timed("a", "A", ts("01"), ts("01")),
    ]),
    expected: [observed("agent:A", "agent:B")],
  },
  {
    id: "start-tie-breaks-on-span-id-swapped",
    pins: "rule 3: swapping the ids flips the edge",
    tree: underRoot([
      timed("b", "A", ts("01"), ts("01")),
      timed("a", "B", ts("01"), ts("01")),
    ]),
    expected: [observed("agent:B", "agent:A")],
  },
  {
    id: "microsecond-precision",
    pins: "rule 3: starts compare at microsecond precision",
    tree: underRoot([
      timed("a", "A", ts("01.000002"), ts("01.000002")),
      timed("b", "B", ts("01.000001"), ts("01.000001")),
    ]),
    expected: [observed("agent:B", "agent:A")],
  },
  {
    id: "sub-microsecond-digits-truncate",
    pins: "rule 3: digits past 6 are truncated, so .0000019 ties .000001",
    tree: underRoot([
      timed("b", "B", ts("01.000001"), ts("01.000001")),
      timed("a", "A", ts("01.0000019"), ts("01.0000019")),
    ]),
    expected: [observed("agent:A", "agent:B")],
  },
  {
    id: "missing-end-uses-latency",
    pins: "rule 4: missing end = start + latency_ms",
    tree: underRoot([
      timed("a", "A", ts("01"), null, { latency_ms: 1000 }),
      timed("b", "B", ts("02"), ts("03")),
    ]),
    expected: [observed("agent:A", "agent:B")],
  },
  {
    id: "missing-end-latency-overlaps-next",
    pins: "rule 4: start + latency_ms past the next start is concurrent",
    tree: underRoot([
      timed("a", "A", ts("01"), null, { latency_ms: 1000 }),
      timed("b", "B", ts("01.5"), ts("03")),
    ]),
    expected: [],
  },
  {
    id: "missing-end-and-latency-blocks-only-that-pair",
    pins: "rule 4: no end and no latency counts as overlapping",
    tree: underRoot([
      timed("a", "A", ts("01"), null),
      timed("b", "B", ts("02"), ts("03")),
      timed("c", "C", ts("04"), ts("05")),
    ]),
    expected: [observed("agent:B", "agent:C")],
  },
  {
    id: "missing-or-unparseable-start",
    pins: "rule 4 + confirm (c): no edge touches it; it sorts after valid starts",
    tree: underRoot([
      timed("a1", "A", ts("01"), ts("02")),
      timed("0bad", "X", "bad", ts("05")),
      timed("b1", "B", ts("03"), ts("04")),
      timed("0null", "Y", null, null),
    ]),
    expected: [observed("agent:A", "agent:B")],
  },
  NO_ZONE_CASE,
  {
    id: "zone-offsets-are-applied",
    pins: "parser: +05:30, +0530, +05 and -05:30 offsets",
    tree: underRoot([
      timed("a", "A", "2026-08-06T15:30:01+05:30", "2026-08-06T15:30:02+05:30"),
      timed("b", "B", ts("02"), "2026-08-06T15:30:03+0530"),
      timed("c", "C", "2026-08-06T15:00:03+05", "2026-08-06T15:00:04+05"),
      timed("d", "D", "2026-08-06T04:30:04-05:30", ts("05")),
    ]),
    expected: [
      observed("agent:A", "agent:B"),
      observed("agent:B", "agent:C"),
      observed("agent:C", "agent:D"),
    ],
  },
  {
    id: "explicit-mode-keys-and-unkeyed-drop",
    pins: "rule 2 + confirm (b): graph.node.id keys; unkeyed spans dropped before adjacency; keyed children stay under their span parent",
    tree: [
      timed("root", "orchestrator", ts("00"), ts("10"), {
        children: [
          timed("a", "ignored-a", ts("01"), ts("02"), {
            attrs: { "graph.node.id": "alpha" },
          }),
          timed("x", "unkeyed", ts("01.5"), ts("03.5")),
          timed("b", "ignored-b", ts("03"), ts("04"), {
            attrs: { "graph.node.id": "beta" },
          }),
        ],
      }),
      timed("g", "ignored-g", ts("11"), ts("12"), {
        attrs: { "graph.node.id": "gamma" },
      }),
    ],
    expected: [observed("alpha", "beta")],
  },
  {
    id: "no-edges-across-levels",
    pins: "rule 3: only siblings are linked",
    tree: underRoot([
      timed("gen", "generation", ts("01"), ts("06"), {
        children: [timed("llm", "answer", ts("02"), ts("05"), { type: "llm" })],
      }),
      timed("eval", "evaluation", ts("07"), ts("08")),
    ]),
    expected: [observed("agent:generation", "agent:evaluation")],
  },
  {
    id: "different-parents-never-linked",
    pins: "rule 3: children of different parents are not siblings",
    tree: [
      timed("root-a", "root-a", ts("00"), ts("10"), {
        children: [timed("a", "branch-a", ts("01"), ts("02"))],
      }),
      timed("root-b", "root-b", ts("00"), ts("10"), {
        children: [timed("b", "branch-b", ts("03"), ts("04"))],
      }),
    ],
    expected: [],
  },
  {
    id: "id-less-parents-keep-separate-groups",
    pins: "rule 3: siblings group by parent entry, so the children of two id-less parents are never linked across parents",
    tree: underRoot([
      idless("P1", ts("01"), ts("04"), {
        children: [
          timed("a1", "A", ts("02"), ts("03")),
          timed("b1", "B", ts("03"), ts("04")),
        ],
      }),
      idless("P2", ts("05"), ts("08"), {
        children: [
          timed("a2", "A", ts("06"), ts("07")),
          timed("b2", "B", ts("07"), ts("08")),
        ],
      }),
    ]),
    // Grouping by parent span id would merge both child lists and add B->A.
    expected: [
      observed("agent:P1", "agent:P2"),
      observed("agent:A", "agent:B", 2),
    ],
  },
  {
    id: "null-id-parent-children-stay-off-top-level",
    pins: "rule 3: the children of a null-id span do not join the top-level group",
    tree: [
      timed(null, "parent", ts("00"), ts("01"), {
        children: [timed("c", "child", ts("02"), ts("03"))],
      }),
      timed("t", "tail", ts("04"), ts("05")),
    ],
    // Grouping by parent span id (null) would give parent->child->tail.
    expected: [observed("agent:parent", "agent:tail")],
  },
  {
    id: "top-level-spans-are-one-group",
    pins: "confirm (a): top-level entries are siblings of one another",
    tree: [
      timed("r1", "first", ts("00"), ts("01")),
      timed("r2", "second", ts("02"), ts("03")),
    ],
    expected: [observed("agent:first", "agent:second")],
  },
  {
    id: "self-loop",
    pins: "rule 5: the same key twice in a row is a self-loop",
    tree: underRoot([
      timed("a1", "A", ts("01"), ts("02")),
      timed("a2", "A", ts("02"), ts("03")),
      timed("a3", "A", ts("03"), ts("04")),
    ]),
    expected: [observed("agent:A", "agent:A", 2)],
  },
  {
    id: "latency-rounds-half-up-edge",
    pins: "confirm (e), paired with the next row: 0.0025 ms rounds to 3 us",
    tree: underRoot([
      timed("a", "A", ts("01.000000"), null, { latency_ms: 0.0025 }),
      timed("b", "B", ts("01.000003"), ts("01.000004")),
    ]),
    expected: [observed("agent:A", "agent:B")],
  },
  {
    id: "latency-rounds-half-up-no-edge",
    pins: "confirm (e): half-even (2 us) would give an edge here",
    tree: underRoot([
      timed("a", "A", ts("01.000000"), null, { latency_ms: 0.0025 }),
      timed("b", "B", ts("01.000002"), ts("01.000004")),
    ]),
    expected: [],
  },
  {
    id: "negative-latency-is-missing",
    pins: "confirm (f): a negative latency_ms counts as missing",
    tree: underRoot([
      timed("a", "A", ts("01"), null, { latency_ms: -5 }),
      timed("b", "B", ts("02"), ts("03")),
    ]),
    expected: [],
  },
  {
    id: "non-string-timestamp-is-missing",
    pins: "confirm (g): only string timestamps are accepted",
    tree: underRoot([
      // Epoch ms for 10:00:00Z / 10:00:00.500Z: read as numbers, X would
      // sort first and link to A.
      timed("0num", "X", 1786010400000, 1786010400500),
      timed("a", "A", ts("01"), ts("02")),
      timed("b", "B", ts("03"), ts("04")),
    ]),
    expected: [observed("agent:A", "agent:B")],
  },
];

const ZONE_INDEPENDENT_CASES = OBSERVED_ORDER_CASES.filter(
  (row) => row !== NO_ZONE_CASE,
);

const edgePairs = (graph) =>
  graph.edges
    .filter(
      (edge) => !edge.source.startsWith("__") && !edge.target.startsWith("__"),
    )
    .map((edge) => `${edge.source}->${edge.target}`)
    .sort();

const pathPairs = (graph) =>
  graph.path_edges.map((edge) => `${edge.source}->${edge.target}`).sort();

describe("buildTraceGraph recorded hierarchy", () => {
  it("keeps every sibling on its authoritative parent edge", () => {
    const graph = buildTraceGraph([
      entry(
        "root",
        "root",
        "2026-08-06T10:00:00.000Z",
        "2026-08-06T10:00:10.000Z",
        [
          entry(
            "a",
            "lookup",
            "2026-08-06T10:00:01.000Z",
            "2026-08-06T10:00:03.000Z",
          ),
          entry(
            "b",
            "guard",
            "2026-08-06T10:00:01.500Z",
            "2026-08-06T10:00:04.000Z",
          ),
          entry(
            "c",
            "answer",
            "2026-08-06T10:00:05.000Z",
            "2026-08-06T10:00:06.000Z",
          ),
        ],
      ),
    ]);

    expect(edgePairs(graph)).toEqual([
      "agent:root->agent:answer",
      "agent:root->agent:guard",
      "agent:root->agent:lookup",
    ]);
    expect(pathPairs(graph)).toEqual([]);
  });

  it("does not connect unrelated branches that happen at adjacent times", () => {
    const graph = buildTraceGraph([
      entry(
        "root-a",
        "root-a",
        "2026-08-06T10:00:00.000Z",
        "2026-08-06T10:00:10.000Z",
        [
          entry(
            "a",
            "branch-a",
            "2026-08-06T10:00:01.000Z",
            "2026-08-06T10:00:02.000Z",
          ),
        ],
      ),
      entry(
        "root-b",
        "root-b",
        "2026-08-06T10:00:00.000Z",
        "2026-08-06T10:00:10.000Z",
        [
          entry(
            "b",
            "branch-b",
            "2026-08-06T10:00:03.000Z",
            "2026-08-06T10:00:04.000Z",
          ),
        ],
      ),
    ]);

    expect(edgePairs(graph)).not.toContain("agent:branch-a->agent:branch-b");
    expect(edgePairs(graph)).not.toContain("agent:branch-b->agent:branch-a");
  });

  it("does not infer a sibling path from non-overlapping timestamps", () => {
    const graph = buildTraceGraph([
      entry(
        "root",
        "root",
        "2026-08-06T10:00:00.000Z",
        "2026-08-06T10:00:10.000Z",
        [
          entry(
            "generation",
            "generation",
            "2026-08-06T10:00:01.000Z",
            "2026-08-06T10:00:06.000Z",
            [
              entry(
                "llm",
                "answer",
                "2026-08-06T10:00:02.000Z",
                "2026-08-06T10:00:05.000Z",
              ),
            ],
          ),
          entry(
            "evaluation",
            "evaluation",
            "2026-08-06T10:00:07.000Z",
            "2026-08-06T10:00:08.000Z",
          ),
        ],
      ),
    ]);

    expect(edgePairs(graph)).toEqual([
      "agent:generation->agent:answer",
      "agent:root->agent:evaluation",
      "agent:root->agent:generation",
    ]);
    expect(pathPairs(graph)).toEqual([]);
  });

  it("does not chain siblings when their parent span closed before they ran", () => {
    // TH-4321: an orchestrating agent span that returns before the work it
    // dispatched leaves its children back to back in time. The retired
    // timestamp-step inference turned exactly this shape into
    // input -> intent -> quality -> response, although every step is an
    // independent child of the agent.
    const graph = buildTraceGraph([
      entry(
        "agent",
        "Agent",
        "2026-04-20T08:00:00.000Z",
        "2026-04-20T08:00:00.500Z",
        [
          entry(
            "ip",
            "input_processing",
            "2026-04-20T08:00:01.000Z",
            "2026-04-20T08:00:02.000Z",
          ),
          entry(
            "ic",
            "intent_classification",
            "2026-04-20T08:00:02.000Z",
            "2026-04-20T08:00:03.000Z",
          ),
          entry(
            "qc",
            "quality_check",
            "2026-04-20T08:00:03.000Z",
            "2026-04-20T08:00:04.000Z",
          ),
          entry(
            "rg",
            "response_generation",
            "2026-04-20T08:00:04.000Z",
            "2026-04-20T08:00:09.000Z",
            [
              entry(
                "pb",
                "prompt_building",
                "2026-04-20T08:00:04.500Z",
                "2026-04-20T08:00:06.000Z",
              ),
            ],
          ),
        ],
      ),
    ]);

    expect(edgePairs(graph)).toEqual([
      "agent:Agent->agent:input_processing",
      "agent:Agent->agent:intent_classification",
      "agent:Agent->agent:quality_check",
      "agent:Agent->agent:response_generation",
      "agent:response_generation->agent:prompt_building",
    ]);
    expect(pathPairs(graph)).toEqual([]);
  });

  it("uses hierarchy regardless of malformed sibling timestamps", () => {
    const graph = buildTraceGraph([
      entry("root", "root", "bad", "bad", [
        entry("a", "a", "bad", "bad"),
        entry("b", "b", "2026-08-06T10:00:03.000Z", "2026-08-06T10:00:04.000Z"),
      ]),
    ]);

    expect(edgePairs(graph)).toEqual([
      "agent:root->agent:a",
      "agent:root->agent:b",
    ]);
  });

  it("keeps explicit graph metadata authoritative", () => {
    const graph = buildTraceGraph([
      entry("a", "ignored-a", "bad", "bad", [], { "graph.node.id": "alpha" }),
      entry("b", "ignored-b", "bad", "bad", [], {
        "graph.node.id": "beta",
        "graph.node.parent_id": "alpha",
      }),
    ]);

    expect(edgePairs(graph)).toContain("alpha->beta");
    expect(graph.path_edges).toEqual([]);
  });

  it("drops edges whose graph.node.parent_id references a missing node", () => {
    const graph = buildTraceGraph([
      entry("root", "agent", "2026-08-06T10:00:00.000Z", "2026-08-06T10:00:05.000Z", [
        entry("child", "writer", "2026-08-06T10:00:01.000Z", "2026-08-06T10:00:02.000Z", [], {
          "graph.node.id": "writer",
          "graph.node.parent_id": "planner",
        }),
        entry("next", "reviewer", "2026-08-06T10:00:03.000Z", "2026-08-06T10:00:04.000Z", [], {
          "graph.node.id": "reviewer",
          "graph.node.parent_id": "writer",
        }),
      ]),
    ]);

    expect(graph.nodes.map((node) => node.id)).toEqual([
      "__start__",
      "writer",
      "reviewer",
      "__end__",
    ]);
    expect(edgePairs(graph)).toEqual(["writer->reviewer"]);
    expect(() => computeSankeyLayout(graph)).not.toThrow();
  });

  it("normalizes numeric graph.node.id and graph.node.parent_id values to strings", () => {
    const graph = buildTraceGraph([
      entry("a", "first", "2026-08-06T10:00:00.000Z", "2026-08-06T10:00:01.000Z", [], {
        "graph.node.id": 101,
      }),
      entry("b", "second", "2026-08-06T10:00:02.000Z", "2026-08-06T10:00:03.000Z", [], {
        "graph.node.id": 202,
        "graph.node.parent_id": 101,
      }),
    ]);

    expect(graph.nodes.map((node) => node.id)).toEqual([
      "__start__",
      "101",
      "202",
      "__end__",
    ]);
    expect(edgePairs(graph)).toEqual(["101->202"]);
    expect(() => computeSankeyLayout(graph)).not.toThrow();
  });

  it("emits the canonical graph fields without inventing camelCase aliases", () => {
    const graph = buildTraceGraph([
      entry(
        "root",
        "root",
        "2026-08-06T10:00:00.000Z",
        "2026-08-06T10:00:01.000Z",
      ),
    ]);
    const root = graph.nodes.find((node) => node.id === "agent:root");

    expect(root).toEqual(
      expect.objectContaining({
        span_count: 1,
        avg_latency_ms: 0,
        total_tokens: 0,
        total_cost: 0,
        error_count: 0,
        trace_count: 1,
      }),
    );
    expect(root).not.toHaveProperty("spanCount");
    expect(graph.edges[0]).toEqual(
      expect.objectContaining({
        transition_count: 1,
        avg_latency_ms: 0,
        total_tokens: 0,
        total_cost: 0,
        error_count: 0,
        trace_count: 1,
        is_self_loop: false,
      }),
    );
    expect(() =>
      TracerTraceAgentGraphResponse.parse({ status: true, result: graph }),
    ).not.toThrow();
  });

  it("rejects a malformed span-tree payload instead of rendering empty data", () => {
    expect(() => buildTraceGraph(null)).toThrow(
      "Trace graph requires a span-tree array",
    );
  });
});

describe("buildObservedOrderEdges", () => {
  it.each(ZONE_INDEPENDENT_CASES)("$id", ({ tree, expected }) => {
    expect(buildObservedOrderEdges(tree)).toEqual(expected);
  });

  it(`${NO_ZONE_CASE.id} (local zone pinned to Asia/Kolkata)`, () => {
    const previousTz = process.env.TZ;
    process.env.TZ = "Asia/Kolkata";
    try {
      // Fails instead of passing vacuously if the zone change did not apply.
      expect(new Date(2026, 0, 1).getTimezoneOffset()).toBe(-330);
      expect(buildObservedOrderEdges(NO_ZONE_CASE.tree)).toEqual(
        NO_ZONE_CASE.expected,
      );
    } finally {
      if (previousTz === undefined) {
        delete process.env.TZ;
      } else {
        process.env.TZ = previousTz;
      }
    }
  });

  it("keeps every case id unique so backend mirrors can match rows", () => {
    const ids = OBSERVED_ORDER_CASES.map((row) => row.id);
    expect(new Set(ids).size).toBe(ids.length);
  });

  it("rejects a non-array span tree with the topology error message", () => {
    expect(() => buildObservedOrderEdges(null)).toThrow(
      "Trace graph requires a span-tree array",
    );
    expect(() => buildObservedOrderEdges(undefined)).toThrow(
      "Trace graph requires a span-tree array",
    );
  });

  it("returns no edges for an empty span tree", () => {
    expect(buildObservedOrderEdges([])).toEqual([]);
  });

  it("does not mutate the span tree it reads", () => {
    const tree = JSON.parse(JSON.stringify(ABAB_TREE));
    buildObservedOrderEdges(tree);
    expect(tree).toEqual(ABAB_TREE);
  });
});

describe("buildTraceGraph default output with observed order available", () => {
  const zeroMetrics = {
    avg_latency_ms: 0,
    total_tokens: 0,
    total_cost: 0,
    error_count: 0,
    trace_count: 1,
  };
  const spanNode = (id, name, span_count) => ({
    id,
    name,
    type: "agent",
    span_count,
    ...zeroMetrics,
    evals: [],
    annotations: [],
    _hasMatch: true,
  });
  const sentinel = (id, name, type) => ({
    id,
    name,
    type,
    span_count: 0,
    ...zeroMetrics,
  });
  const topologyEdge = (source, target, transition_count) => ({
    source,
    target,
    transition_count,
    ...zeroMetrics,
    is_self_loop: false,
  });

  it("is unchanged for an A,B,A,B tree and never carries observed order", () => {
    expect(buildObservedOrderEdges(ABAB_TREE)).not.toEqual([]);

    const graph = buildTraceGraph(ABAB_TREE);

    expect(Object.keys(graph)).toEqual([
      "nodes",
      "edges",
      "path_edges",
      "nodeToSpanIds",
    ]);
    expect(graph).not.toHaveProperty("observed_order_edges");
    expect(graph.path_edges).toEqual([]);
    expect(graph).toEqual({
      nodes: [
        sentinel("__start__", "Start", "start"),
        spanNode("agent:root", "root", 1),
        spanNode("agent:A", "A", 2),
        spanNode("agent:B", "B", 2),
        sentinel("__end__", "End", "end"),
      ],
      edges: [
        topologyEdge("agent:root", "agent:A", 2),
        topologyEdge("agent:root", "agent:B", 2),
        topologyEdge("__start__", "agent:root", 1),
        topologyEdge("agent:A", "__end__", 1),
        topologyEdge("agent:B", "__end__", 1),
      ],
      path_edges: [],
      nodeToSpanIds: {
        "agent:root": ["root"],
        "agent:A": ["a1", "a2"],
        "agent:B": ["b1", "b2"],
      },
    });
    expect(() =>
      TracerTraceAgentGraphResponse.parse({ status: true, result: graph }),
    ).not.toThrow();
  });

  it("returns the same topology before and after observed order is built", () => {
    const before = buildTraceGraph(ABAB_TREE);
    buildObservedOrderEdges(ABAB_TREE);
    expect(buildTraceGraph(ABAB_TREE)).toEqual(before);
  });
});
