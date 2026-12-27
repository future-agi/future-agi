import { describe, expect, it, vi } from "vitest";
import { FILTER_CONTRACT, COLUMN_TYPE_ALIASES } from "src/api/contracts/filter-contract.generated";
import {
  CREATED_AT,
  buildDefaultDateEntry,
  combineGraphFilters,
  createAgentNodeClickHandler,
  isCreatedAtFilter,
  isFilterableAgentNode,
  resolveAgentGraphProjectScopes,
  selectPanelGraphFilters,
  singleProjectIdFromFilters,
  toggleAgentNodeTypeFilter,
} from "../graphFilterUtils";
import {
  FILTER_FOR_ERRORS,
  FILTER_FOR_HAS_EVAL,
  FILTER_FOR_NON_ANNOTATED,
} from "../../common";

const dateFilter = {
  dateFilter: ["2026-07-01T00:00:00.000Z", "2026-07-08T00:00:00.000Z"],
};

const nonNativeTypes = [
  ...FILTER_CONTRACT.columnTypes.allowed.filter((type) => !["NORMAL", "SYSTEM_METRIC"].includes(type)),
  ...Object.keys(COLUMN_TYPE_ALIASES).filter((alias) => COLUMN_TYPE_ALIASES[alias] !== "SYSTEM_METRIC"),
];

const statusFilter = {
  id: "fe-key-1",
  column_id: "status",
  filter_config: {
    col_type: "NORMAL",
    filter_type: "text",
    filter_op: "equals",
    filter_value: "SUCCESS",
  },
};

const createdAtFilter = {
  column_id: CREATED_AT,
  filter_config: {
    filter_type: "datetime",
    filter_op: "between",
    filter_value: ["2026-07-01T00:00:00.000Z", "2026-07-02T00:00:00.000Z"],
  },
};

const metricFilter = {
  id: "fe-key-2",
  column_id: "latency",
  filter_config: {
    col_type: "SYSTEM_METRIC",
    filter_type: "number",
    filter_op: "greater_than",
    filter_value: 2,
  },
};

const nameFilter = {
  id: "fe-key-3",
  column_id: "trace_name",
  filter_config: {
    col_type: "NORMAL",
    filter_type: "text",
    filter_op: "contains",
    filter_value: "checkout",
  },
};

const propertyFilter = {
  id: "fe-key-4",
  registryId: "custom_attribute:customer.plan",
  column_id: "customer.plan",
  filter_config: {
    col_type: "SPAN_ATTRIBUTE",
    filter_type: "text",
    filter_op: "equals",
    filter_value: "enterprise",
  },
};

describe("combineGraphFilters", () => {
  it.each(nonNativeTypes)("does not borrow native time from explicit %s", (col_type) => {
    const typed = { column_id: "created_at", filter_config: { col_type, filter_type: "datetime", filter_op: "between", filter_value: dateFilter.dateFilter } };
    expect(isCreatedAtFilter(typed)).toBe(false);
    expect(combineGraphFilters({ filters: [typed], dateFilter })).toEqual([typed, ...buildDefaultDateEntry([], dateFilter)]);
    expect(combineGraphFilters({ filters: [createdAtFilter, typed], dateFilter })).toEqual([typed, createdAtFilter]);
  });

  it.each([undefined, "NORMAL", "SYSTEM_METRIC", "system"])("keeps native date scope for %s", (col_type) => {
    const native = { ...createdAtFilter, filter_config: { ...createdAtFilter.filter_config, ...(col_type && { col_type }) } };
    expect(isCreatedAtFilter(native)).toBe(true);
    expect(combineGraphFilters({ filters: [native], dateFilter })).toEqual([native]);
  });

  it("prefers nested source identity over conflicting legacy root date metadata", () => {
    const typed = { ...createdAtFilter, col_type: "SYSTEM_METRIC", filter_config: { ...createdAtFilter.filter_config, col_type: "SPAN_ATTRIBUTE" } };
    expect(isCreatedAtFilter(typed)).toBe(false);
  });

  it("source audit: raw created_at must not replace the selected graph time window", () => {
    const raw = { column_id: "created_at", filter_config: { col_type: "SPAN_ATTRIBUTE", filter_type: "text", filter_op: "equals", filter_value: "customer-value" } };
    expect(combineGraphFilters({ filters: [raw], dateFilter })).toEqual([raw, ...buildDefaultDateEntry([], dateFilter)]);
  });

  it("source audit: raw created_at must not be deduplicated against a native date", () => {
    const raw = { column_id: "created_at", filter_config: { col_type: "SPAN_ATTRIBUTE", filter_type: "text", filter_op: "not_equals", filter_value: "customer-value" } };
    expect(combineGraphFilters({ filters: [createdAtFilter, raw], dateFilter })).toEqual([raw, createdAtFilter]);
  });

  it("users/sessions mode (extraFilters omitted): non-date filters survive", () => {
    const result = combineGraphFilters({
      filters: [statusFilter, createdAtFilter],
      extraFilters: undefined,
      dateFilter,
      hasEvalFilter: false,
    });
    expect(result.map((f) => f.column_id)).toEqual(["status", CREATED_AT]);
  });

  it("trace/span mode preserves validated filters when extraFilters is empty", () => {
    const result = combineGraphFilters({
      filters: [statusFilter, createdAtFilter],
      extraFilters: [],
      dateFilter,
      hasEvalFilter: false,
    });
    expect(result.map((f) => f.column_id)).toEqual(["status", CREATED_AT]);
  });

  it("preserves status, name, and property filters while applying graph filters", () => {
    const result = combineGraphFilters({
      filters: [statusFilter, nameFilter, propertyFilter, createdAtFilter],
      extraFilters: [metricFilter],
      dateFilter,
      hasEvalFilter: false,
    });
    expect(result).toEqual([
      statusFilter,
      nameFilter,
      propertyFilter,
      metricFilter,
      createdAtFilter,
    ]);
  });

  it("adds a default created_at entry only when none exists", () => {
    const withExplicit = combineGraphFilters({
      filters: [createdAtFilter],
      extraFilters: [],
      dateFilter,
      hasEvalFilter: false,
    });
    expect(withExplicit.filter((f) => f.column_id === CREATED_AT)).toHaveLength(
      1,
    );

    const withDefault = combineGraphFilters({
      filters: [],
      extraFilters: [],
      dateFilter,
      hasEvalFilter: false,
    });
    expect(withDefault).toHaveLength(1);
    expect(withDefault[0].column_id).toBe(CREATED_AT);
    expect(withDefault[0].filter_config.filter_op).toBe("between");
  });

  it("preserves all explicit created_at filters so graphs intersect bounds like the trace table", () => {
    const explicitGraphDateFilter = {
      ...createdAtFilter,
      filter_config: {
        ...createdAtFilter.filter_config,
        filter_value: ["2026-06-01T00:00:00.000Z", "2026-06-02T00:00:00.000Z"],
      },
    };

    const result = combineGraphFilters({
      filters: [statusFilter, createdAtFilter],
      extraFilters: [metricFilter, explicitGraphDateFilter],
      dateFilter,
      hasEvalFilter: false,
    });

    expect(result).toEqual([
      statusFilter,
      metricFilter,
      createdAtFilter,
      explicitGraphDateFilter,
    ]);
    expect(result.filter(isCreatedAtFilter)).toHaveLength(2);
  });

  it("appends the has-eval filter when enabled", () => {
    const result = combineGraphFilters({
      filters: [],
      extraFilters: [],
      dateFilter: undefined,
      hasEvalFilter: true,
    });
    expect(result).toEqual([FILTER_FOR_HAS_EVAL]);
  });

  it.each([
    [false, false, []],
    [true, false, ["status"]],
    [false, true, ["has_annotation"]],
    [true, true, ["status", "has_annotation"]],
  ])(
    "keeps Display filters aligned for errors=%s nonAnnotated=%s",
    (errors, nonAnnotated, expectedColumns) => {
      const metricFilters = [
        ...(errors ? [FILTER_FOR_ERRORS] : []),
        ...(nonAnnotated ? [FILTER_FOR_NON_ANNOTATED] : []),
      ];
      const result = combineGraphFilters({
        filters: [],
        extraFilters: [],
        metricFilters,
        dateFilter: undefined,
        hasEvalFilter: false,
      });

      expect(result.map((filter) => filter.column_id)).toEqual(expectedColumns);
    },
  );

  it("composes Basic, Display, eval-only, and date filters once", () => {
    const result = combineGraphFilters({
      filters: [],
      extraFilters: [metricFilter],
      metricFilters: [FILTER_FOR_ERRORS, FILTER_FOR_NON_ANNOTATED],
      dateFilter,
      hasEvalFilter: true,
    });

    expect(result.map((filter) => filter.column_id)).toEqual([
      "latency",
      "status",
      "has_annotation",
      "has_eval",
      CREATED_AT,
    ]);
  });
});

describe("buildDefaultDateEntry", () => {
  it("returns empty when a created_at filter already exists", () => {
    expect(buildDefaultDateEntry([createdAtFilter], dateFilter)).toEqual([]);
  });

  it("returns empty when the date range is incomplete", () => {
    expect(buildDefaultDateEntry([], { dateFilter: [null, null] })).toEqual([]);
    expect(buildDefaultDateEntry([], undefined)).toEqual([]);
  });
});

describe("selectPanelGraphFilters", () => {
  const primary = [metricFilter];
  const compare = [statusFilter];

  it("hydrates the panel from compare filters when editing the compare graph", () => {
    // Regression: the panel was always fed the primary extraFilters, so
    // opening the Compare Graph filter panel showed primary filters and
    // applying wiped the existing compare-only filters.
    expect(selectPanelGraphFilters("compare", primary, compare)).toBe(compare);
  });

  it("hydrates from primary filters otherwise", () => {
    expect(selectPanelGraphFilters("primary", primary, compare)).toBe(primary);
    expect(selectPanelGraphFilters(undefined, primary, compare)).toBe(primary);
  });
});

describe("singleProjectIdFromFilters", () => {
  it.each(nonNativeTypes)("does not borrow project scope from explicit %s", (col_type) => {
    const typed = { column_id: "project_id", filter_config: { col_type, filter_type: "text", filter_op: "in", filter_value: ["raw-project"] } };
    const native = { column_id: "project_id", filter_config: { col_type: "SYSTEM_METRIC", filter_type: "text", filter_op: "equals", filter_value: "native-project" } };
    expect(singleProjectIdFromFilters([typed])).toBeNull();
    expect(singleProjectIdFromFilters([typed, native])).toBe("native-project");
    expect(resolveAgentGraphProjectScopes({ primaryFilters: [typed], compareFilters: [native] })).toEqual({ primaryProjectId: null, compareProjectId: "native-project" });
  });

  it.each([undefined, "NORMAL", "SYSTEM_METRIC", "system"])("keeps positive native project scope for %s", (col_type) => {
    const native = { column_id: "project_id", filter_config: { filter_type: "text", filter_op: "in", filter_value: ["native-project"], ...(col_type && { col_type }) } };
    expect(singleProjectIdFromFilters([native])).toBe("native-project");
    expect(singleProjectIdFromFilters([{ ...native, filter_config: { ...native.filter_config, filter_op: "not_in" } }])).toBeNull();
  });

  it("prefers nested source identity over conflicting legacy root project metadata", () => {
    expect(singleProjectIdFromFilters([{ column_id: "project_id", col_type: "SYSTEM_METRIC", filter_config: { col_type: "SPAN_ATTRIBUTE", filter_type: "text", filter_op: "equals", filter_value: "raw-project" } }])).toBeNull();
  });

  it.each([
    ["equals", "project-1"],
    ["is", "project-1"],
    ["in", ["project-1"]],
  ])("extracts one positive project scope for %s", (filterOp, filterValue) => {
    expect(
      singleProjectIdFromFilters([
        {
          column_id: "project_id",
          filter_config: {
            filter_type: "text",
            filter_op: filterOp,
            filter_value: filterValue,
          },
        },
      ]),
    ).toBe("project-1");
  });

  it.each([
    ["in", ["project-1", "project-2"]],
    ["not_in", ["project-1"]],
    ["not_equals", "project-1"],
  ])("does not invent a single scope for %s %j", (filterOp, filterValue) => {
    expect(
      singleProjectIdFromFilters([
        {
          column_id: "project_id",
          filter_config: { filter_op: filterOp, filter_value: filterValue },
        },
      ]),
    ).toBeNull();
  });

  it("fails closed when multiple Project filters are present", () => {
    const filter = {
      column_id: "project_id",
      filter_config: { filter_op: "in", filter_value: ["project-1"] },
    };
    expect(singleProjectIdFromFilters([filter, filter])).toBeNull();
  });
});

describe("resolveAgentGraphProjectScopes", () => {
  const projectFilter = (projectId) => ({
    column_id: "project_id",
    filter_config: {
      filter_op: "equals",
      filter_value: projectId,
    },
  });

  it("uses the route project for both panes on a project Observe page", () => {
    expect(
      resolveAgentGraphProjectScopes({
        routeProjectId: "route-project",
        primaryFilters: [projectFilter("ignored-primary")],
        compareFilters: [projectFilter("ignored-compare")],
      }),
    ).toEqual({
      primaryProjectId: "route-project",
      compareProjectId: "route-project",
    });
  });

  it("keeps primary and compare project filters independent in user detail", () => {
    expect(
      resolveAgentGraphProjectScopes({
        routeProjectId: null,
        primaryFilters: [projectFilter("primary-project")],
        compareFilters: [projectFilter("compare-project")],
      }),
    ).toEqual({
      primaryProjectId: "primary-project",
      compareProjectId: "compare-project",
    });
  });
});

describe("isFilterableAgentNode", () => {
  it.each([
    ["agent node", { id: "agent:planner", type: "agent", name: "planner" }],
    [
      "tool node with explicit is_aggregate false",
      { id: "tool:search", type: "tool", name: "search", is_aggregate: false },
    ],
    ["llm node", { id: "llm:chat", type: "llm", name: "chat" }],
  ])("returns true for %s", (_, node) => {
    expect(isFilterableAgentNode(node)).toBe(true);
  });

  it.each([
    ["null", null],
    ["undefined", undefined],
    ["node without type", { id: "agent:missing" }],
    ["node with blank type", { id: "agent:blank", type: "   " }],
    ["start sentinel", { id: "__start__", type: "start" }],
    ["end sentinel", { id: "__end__", type: "end" }],
    [
      "overflow bucket with is_aggregate and aggregate type",
      {
        id: "aggregate:other",
        name: "Other nodes",
        type: "aggregate",
        is_aggregate: true,
        member_count: 12,
      },
    ],
    [
      "overflow bucket with aggregate type only",
      { id: "aggregate:other", name: "Other nodes", type: "aggregate" },
    ],
    [
      "overflow bucket with uppercase aggregate type",
      { id: "aggregate:other", name: "Other nodes", type: "AGGREGATE" },
    ],
    [
      "node flagged with is_aggregate true",
      { id: "tool:grouped", name: "Grouped tools", type: "tool", is_aggregate: true },
    ],
  ])("returns false for %s", (_, node) => {
    expect(isFilterableAgentNode(node)).toBe(false);
  });
});

describe("toggleAgentNodeTypeFilter", () => {
  const existingNonNodeFilter = {
    column_id: "status",
    filter_config: {
      filter_type: "text",
      filter_op: "in",
      filter_value: ["error"],
    },
  };

  it("adds and toggles off a node_type filter for a normal node", () => {
    const added = toggleAgentNodeTypeFilter([existingNonNodeFilter], {
      id: "tool:lookup",
      type: "tool",
    });
    expect(added).toEqual([
      existingNonNodeFilter,
      {
        column_id: "node_type",
        filter_config: {
          filter_type: "text",
          filter_op: "in",
          filter_value: ["tool"],
        },
      },
    ]);

    const toggledOff = toggleAgentNodeTypeFilter(added, {
      id: "tool:lookup",
      type: "tool",
    });
    expect(toggledOff).toEqual([existingNonNodeFilter]);
  });

  it("leaves existing filters untouched when given an aggregate or sentinel node", () => {
    const existing = [
      existingNonNodeFilter,
      {
        column_id: "node_type",
        filter_config: {
          filter_type: "text",
          filter_op: "in",
          filter_value: ["agent"],
        },
      },
    ];

    expect(
      toggleAgentNodeTypeFilter(existing, {
        id: "aggregate:other",
        name: "Other nodes",
        type: "aggregate",
        is_aggregate: true,
      }),
    ).toBe(existing);

    expect(
      toggleAgentNodeTypeFilter(existing, {
        id: "aggregate:other",
        name: "Other nodes",
        type: "aggregate",
      }),
    ).toBe(existing);

    expect(
      toggleAgentNodeTypeFilter(existing, { id: "__start__", type: "start" }),
    ).toBe(existing);
  });
});

describe("createAgentNodeClickHandler", () => {
  it("isolates primary and compare pane filter updates and ignores aggregate nodes", () => {
    let primaryFilters = [];
    let compareFilters = [];
    const setPrimary = vi.fn((updater) => {
      primaryFilters = updater(primaryFilters);
    });
    const setCompare = vi.fn((updater) => {
      compareFilters = updater(compareFilters);
    });

    const onPrimaryClick = createAgentNodeClickHandler(setPrimary);
    const onCompareClick = createAgentNodeClickHandler(setCompare);

    onCompareClick({ id: "tool:search", type: "tool" });
    expect(setCompare).toHaveBeenCalledTimes(1);
    expect(setPrimary).not.toHaveBeenCalled();
    expect(primaryFilters).toEqual([]);
    expect(compareFilters).toEqual([
      {
        column_id: "node_type",
        filter_config: {
          filter_type: "text",
          filter_op: "in",
          filter_value: ["tool"],
        },
      },
    ]);

    onPrimaryClick({ id: "agent:planner", type: "agent" });
    expect(setPrimary).toHaveBeenCalledTimes(1);
    expect(primaryFilters).toEqual([
      {
        column_id: "node_type",
        filter_config: {
          filter_type: "text",
          filter_op: "in",
          filter_value: ["agent"],
        },
      },
    ]);
    expect(compareFilters[0].filter_config.filter_value).toEqual(["tool"]);

    onCompareClick({
      id: "aggregate:other",
      type: "aggregate",
      is_aggregate: true,
    });
    onPrimaryClick({ id: "__start__", type: "start" });
    expect(setCompare).toHaveBeenCalledTimes(1);
    expect(setPrimary).toHaveBeenCalledTimes(1);

    onCompareClick({ id: "tool:search", type: "tool" });
    expect(compareFilters).toEqual([]);
    expect(primaryFilters[0].filter_config.filter_value).toEqual(["agent"]);
  });
});
