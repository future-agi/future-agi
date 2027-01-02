import { palette } from "src/theme/palette";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClientProvider, QueryClient } from "@tanstack/react-query";
import apiClient from "src/utils/axios";
import * as skillTracesFlag from "src/sections/skills/runtime/skillTracesFlag";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import WidgetEditorView, * as editor from "../WidgetEditorView";

const h = vi.hoisted(() => ({
  dashboard: null,
  dashboardLoading: false,
  workspaceId: "workspace",
  query: { mutate: vi.fn(), reset: vi.fn() },
  write: { mutateAsync: vi.fn(), mutate: vi.fn() },
  // Generic attribute value lookups; a skill filter must never use them.
  resolveFilterOptions: vi.fn(() => ({ options: [] })),
  catalog: {
    metrics: [],
    isLoading: false,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
  },
  agents: { data: [] },
  inventory: { filteredAttributes: [], inventoryControlProps: {} },
  resolveWorkspace: {
    data: undefined,
    isFetching: false,
    error: null,
    refetch: vi.fn(),
  },
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardDetail: () => ({
    data: h.dashboard,
    isLoading: h.dashboardLoading,
  }),
  useDashboardQuery: () => h.query,
  useCreateWidget: () => h.write,
  useUpdateWidget: () => h.write,
  useDeleteWidget: () => h.write,
  useSimulationAgents: () => h.agents,
  usePropertyCatalog: () => h.catalog,
  useLegacyDashboardMetricsPaginated: () => h.catalog,
  isPropertyCatalogNotReadyError: () => false,
  useResolveDashboardWorkspace: () => h.resolveWorkspace,
}));
vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useParams: () => ({ dashboardId: "dashboard", widgetId: "saved-widget" }),
  useNavigate: () => vi.fn(),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ isReady: true, currentWorkspaceId: h.workspaceId }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ isReady: true, currentOrganizationId: "org" }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ authenticated: true, user: { id: "editor" } }),
}));
vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => ({ canDelete: true, isReadOnly: false }),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({
  default: ({ options }) => (
    <div
      data-testid="preview-chart"
      data-colors={JSON.stringify(options.colors)}
    />
  ),
}));
vi.mock("../ChartLegend", () => ({
  default: ({ colors }) => (
    <div data-testid="preview-legend" data-colors={JSON.stringify(colors)} />
  ),
}));
vi.mock("src/components/filter-value-label", () => ({
  default: () => null,
  useResolvedFilterOptions: (...args) => h.resolveFilterOptions(...args),
  shouldShowFilterValueContinuation: () => false,
}));
vi.mock("src/sections/projects/LLMTracing/useCursorAttributeInventory", () => ({
  useLegacyCursorAttributeInventory: () => h.inventory,
  attributeInventoryKey: ({ key, type }) => `${key}:${type}`,
}));

const LABEL = "8900515c-ecac-417e-b0df-18fb7137cbee";
const LABEL_NAME = "e2e-dash10-0-mtvtc72j-numeric";
const EVAL = "11111111-1111-4111-8111-111111111111";
const COLUMN = "22222222-2222-4222-8222-222222222222";
const ATTRIBUTE = " customer.trace_id:start_time ";
const PROJECT_FILTER = {
  column_id: "project",
  property_id: "system_attribute:traces:project",
  display_name: "Project",
  source: "traces",
  output_type: "string",
  filter_config: {
    filter_type: "text",
    filter_op: "in",
    filter_value: ["a407da87-7a8c-4e8f-9605-6998b7a69470"],
    col_type: "SYSTEM_METRIC",
  },
};
const TRACES = {
  id: "trace_count",
  name: "trace_count",
  property_id: "system_attribute:traces:trace_count",
  display_name: "Traces",
  type: "system_metric",
  source: "traces",
  aggregation: "count_distinct",
};
// Literal saved query from D10 h baseline native-reads-writes-scope receipt 131.
// The expected wire is not derived from the hydration helper or query builder.
const SAVED_NUMERIC = {
  project_ids: [],
  time_range: { preset: "7D" },
  granularity: "day",
  metrics: [
    {
      id: LABEL,
      name: LABEL_NAME,
      property_id: `annotation:${LABEL}`,
      display_name: LABEL_NAME,
      type: "annotation_metric",
      source: "both",
      aggregation: "avg",
      label_id: LABEL,
      output_type: "numeric",
    },
    TRACES,
  ],
  filters: [
    PROJECT_FILTER,
    {
      column_id: LABEL,
      property_id: `annotation:${LABEL}`,
      display_name: LABEL_NAME,
      source: "both",
      output_type: "numeric",
      filter_config: {
        filter_type: "number",
        filter_op: "equals",
        filter_value: 25,
        col_type: "ANNOTATION",
      },
    },
  ],
  breakdowns: [
    {
      name: LABEL,
      property_id: `annotation:${LABEL}`,
      display_name: LABEL_NAME,
      type: "annotation_metric",
      source: "both",
      label_id: LABEL,
      output_type: "numeric",
    },
  ],
};

const freeze = (value) => {
  if (value && typeof value === "object") {
    Object.values(value).forEach(freeze);
    Object.freeze(value);
  }
  return value;
};

const queryWith = (metric, breakdowns = []) => ({
  project_ids: [],
  time_range: { preset: "7D" },
  granularity: "day",
  metrics: [metric],
  filters: [],
  breakdowns,
});

// Change only the historically accepted item aliases, not opaque identities,
// filter-config wire fields, or the enclosing query configuration.
const camelItem = (item) => {
  const aliases = {
    display_name: "displayName",
    property_id: "propertyId",
    label_id: "labelId",
    column_id: "columnId",
    attribute_key: "attributeKey",
    attribute_type: "attributeType",
    data_type: "dataType",
    output_type: "outputType",
    eval_key: "evalKey",
    config_id: "configId",
  };
  const types = {
    annotation_metric: "annotationMetric",
    eval_metric: "evalMetric",
    custom_column: "customColumn",
    custom_attribute: "customAttribute",
    system_metric: "systemMetric",
  };
  return Object.fromEntries(
    Object.entries(item).map(([key, value]) => [
      aliases[key] || key,
      key === "type" ? types[value] || value : value,
    ]),
  );
};

async function captureReopen(queryConfig, chartType = "table") {
  const original = structuredClone(queryConfig);
  openSavedWidget(queryConfig, chartType);
  // Run the real initialization effect, debounce and buildQueryConfig. Only
  // the data hooks are mocked; no serializer or hydration implementation is.
  await waitFor(() => expect(h.query.mutate).toHaveBeenCalledOnce(), {
    timeout: 2500,
  });
  expect(h.write.mutate).not.toHaveBeenCalled();
  expect(queryConfig).toEqual(original);
  const [request] = h.query.mutate.mock.calls[0];
  expect(request.refresh).toBe(false);
  expect(request.signal).toBeInstanceOf(AbortSignal);
  return request.queryConfig;
}

// Opens the editor on the saved widget of a dashboard in the current
// workspace, without waiting for its first preview.
function openSavedWidget(queryConfig, chartType = "table") {
  h.dashboard = freeze({
    id: "dashboard",
    name: "Saved identities",
    workspace: h.workspaceId,
    widgets: [
      {
        id: "saved-widget",
        name: "Saved identity widget",
        query_config: queryConfig,
        chart_config: { chart_type: chartType },
      },
    ],
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <WidgetEditorView />
    </QueryClientProvider>,
  );
}

// Skill filters are offered only while skill traces are on.
const enableSkillTraces = () => skillTracesFlag.setSkillTracesOverride(true);

beforeEach(() => {
  vi.clearAllMocks();
  h.dashboard = null;
  h.dashboardLoading = false;
  window.history.replaceState(
    {},
    "",
    "/dashboard/dashboards/dashboard/widgets/saved-widget",
  );
  // Any unmocked browser request is a test error, never a service fallback.
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      throw new Error("Unexpected network request");
    }),
  );
  vi.spyOn(XMLHttpRequest.prototype, "open").mockImplementation(() => {
    throw new Error("Unexpected XMLHttpRequest");
  });
});

afterEach(() => {
  cleanup();
  skillTracesFlag.setSkillTracesOverride(null);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("saved WidgetEditor skill filters", () => {
  const PROJECT = PROJECT_FILTER.filter_config.filter_value[0];
  const RANGE_START = "2026-01-01T00:00:00.000Z";
  const RANGE_END = "2026-01-02T00:00:00.000Z";
  const DENIED = "You cannot view skill values for this project.";
  const NEEDS_PROJECT =
    "Select one observability project to see skill values.";
  const DENIAL = { statusCode: 403, code: "permission_denied" };
  // The custom range chip reads like "Jan 01 - Jan 02".
  const DATE_CHIP = /^[A-Za-z]{3} \d{2} - [A-Za-z]{3} \d{2}$/;

  // An answer of the skill filter-values read, as src/utils/axios gives it.
  const lookupAnswer = (values) => ({ data: { result: { values } } });
  const spyOnLookup = () => vi.spyOn(apiClient, "get");

  const button = (name) => screen.getByRole("button", { name });
  const press = (name) => fireEvent.click(button(name));
  const pressWhenShown = async (name) =>
    fireEvent.click(await screen.findByRole("button", { name }));
  const tickWhenShown = async (name) =>
    fireEvent.click(await screen.findByRole("checkbox", { name }));
  const lastPreview = () => h.query.mutate.mock.lastCall[0].queryConfig;
  const savedOnSave = () => {
    press("Save");
    return h.write.mutateAsync.mock.lastCall[0].data.query_config;
  };

  // The field picker that adds a global filter, or a filter on the first
  // metric.
  const openFieldPicker = (owner) => {
    if (owner === "metric") {
      const [first] = screen.getAllByRole("button", {
        name: "Add filter to this metric",
      });
      fireEvent.click(first);
    } else {
      fireEvent.click(
        screen.getByText("Filter", { selector: ".filter-section-title" }),
      );
    }
  };

  // A saved predicate in the query_config wire format. `colType: null`
  // leaves col_type out, as a plain saved project filter does.
  const savedPredicate = (
    column,
    filterOp,
    filterValue,
    { colType = "SKILL", filterType = "text", ...item } = {},
  ) => ({
    column_id: column,
    ...item,
    filter_config: {
      ...(colType && { col_type: colType }),
      filter_type: filterType,
      filter_op: filterOp,
      filter_value: filterValue,
    },
  });
  const projectFilterFor = (projectId) => ({
    ...PROJECT_FILTER,
    filter_config: {
      ...PROJECT_FILTER.filter_config,
      filter_value: [projectId],
    },
  });

  const SKILL_FIELDS = [
    {
      name: "Skill",
      field: "skill.name",
      column: "skill.id",
      value: COLUMN,
      label: "Refund",
    },
    {
      name: "Skill version",
      field: "skill.version_id",
      column: "skill.version_id",
      value: EVAL,
      label: "Refund v3",
    },
    {
      // An agent recorded without a name: the value is "", with no label.
      name: "Skill agent",
      field: "skill.agent",
      column: "skill.agent",
      value: "",
      label: "Unnamed agent",
    },
  ];

  it.each(
    ["global", "metric"].flatMap((owner) =>
      SKILL_FIELDS.map((entry) => ({ ...entry, owner })),
    ),
  )(
    "picks a $owner $name value from the scoped lookup and saves it",
    async ({ owner, name, field, column, value, label }) => {
      enableSkillTraces();
      const lookup = spyOnLookup().mockResolvedValue(
        lookupAnswer([{ value, label: value === "" ? "" : label }]),
      );
      const perMetric = owner === "metric";
      const savedQuery = queryWith(
        perMetric ? { ...TRACES, filters: [PROJECT_FILTER] } : TRACES,
      );
      savedQuery.time_range = {
        custom_start: RANGE_START,
        custom_end: RANGE_END,
      };
      if (perMetric) {
        // Two widget projects, narrowed to one by the first metric's own
        // project filter. The second metric reads the other project.
        savedQuery.project_ids = [PROJECT, EVAL];
        savedQuery.metrics.push({
          ...TRACES,
          filters: [projectFilterFor(EVAL)],
        });
      } else {
        savedQuery.project_ids = [PROJECT];
      }

      await captureReopen(savedQuery);
      expect(lookup).not.toHaveBeenCalled();
      openFieldPicker(owner);
      await pressWhenShown(`${name} (Traces)`);
      await tickWhenShown(label);
      press("Add");

      // The chip names the value with the label the lookup gave it.
      expect(button(label)).toBeInTheDocument();
      expect(lookup).toHaveBeenCalledOnce();
      const [path, request] = lookup.mock.calls[0];
      expect(path).toBe("/model-hub/skills/filter-values/");
      expect(request.headers).toEqual({
        "X-Organization-Id": "org",
        "X-Workspace-Id": "workspace",
      });
      expect(request.params).toEqual({
        field,
        project_id: PROJECT,
        from: RANGE_START,
        to: RANGE_END,
        limit: 10,
      });
      expect(h.resolveFilterOptions).not.toHaveBeenCalled();

      const expected = structuredClone(savedQuery);
      const ownFilters = perMetric
        ? expected.metrics[0].filters
        : expected.filters;
      ownFilters.push(
        savedPredicate(column, "in", [value], { source: "traces" }),
      );
      await waitFor(() => expect(lastPreview()).toEqual(expected), {
        timeout: 2500,
      });
      expect(savedOnSave()).toEqual(expected);
    },
  );

  const HIDDEN_AGENT = "hidden agent";
  const LEGACY_ROW = {
    metric_type: "system_metric",
    operator: "equal_to",
    source: "traces",
  };
  // How an agent filter may have been saved (`stored`), and the predicate
  // the editor must reopen and save it as (`reopened`).
  const SAVED_AGENT_SHAPES = [
    {
      shape: "nested legacy row",
      scoped: true,
      reopened: () =>
        savedPredicate("skill.agent", "equals", HIDDEN_AGENT, {
          source: "traces",
          group: 4,
        }),
      // The nested predicate is the filter; the outer operand is never shown.
      stored: (canonical) => ({
        ...LEGACY_ROW,
        metric_name: "skill.agent",
        value: "hidden outer operand",
        canonical_filter: canonical,
      }),
    },
    {
      shape: "canonical alias",
      scoped: false,
      reopened: () =>
        savedPredicate("skill_agent", "equals", HIDDEN_AGENT, {
          colType: "SYSTEM_METRIC",
          source: "traces",
        }),
      stored: (canonical) => canonical,
    },
    {
      shape: "flattened alias",
      scoped: true,
      reopened: () =>
        savedPredicate("skill_agent", "equals", HIDDEN_AGENT, {
          colType: "SYSTEM_METRIC",
          source: "traces",
        }),
      stored: () => ({
        ...LEGACY_ROW,
        metric_name: "skill_agent",
        value: HIDDEN_AGENT,
      }),
    },
    {
      shape: "native alias",
      scoped: false,
      reopened: () =>
        savedPredicate("skill_agent", "equals", HIDDEN_AGENT, {
          colType: "NORMAL",
          source: "traces",
        }),
      stored: (canonical) => canonical,
    },
    {
      // No source, on a simulation-workflow widget: still a trace alias.
      shape: "implicit trace alias",
      scoped: false,
      simulationWorkflow: true,
      reopened: () =>
        savedPredicate("skill_agent", "equals", HIDDEN_AGENT, {
          colType: "SYSTEM_METRIC",
        }),
      stored: (canonical) => canonical,
    },
  ];

  it.each(
    ["global", "metric"].flatMap((owner) =>
      SAVED_AGENT_SHAPES.map((entry) => ({ ...entry, owner })),
    ),
  )(
    "reopens a $owner agent filter saved as a $shape without showing its value",
    async ({ owner, scoped, simulationWorkflow, reopened, stored }) => {
      enableSkillTraces();
      const lookup = spyOnLookup().mockRejectedValue(DENIAL);
      const canonical = reopened();
      const metric = simulationWorkflow
        ? { ...TRACES, source: "both" }
        : TRACES;
      const withAgentFilter = (item) => ({
        ...queryWith(
          owner === "metric" ? { ...metric, filters: [item] } : metric,
        ),
        filters: owner === "global" ? [item] : [],
        project_ids: scoped ? [PROJECT] : [],
      });
      const saved = withAgentFilter(stored(canonical));
      if (simulationWorkflow) saved.workflow = "simulation";

      expect(await captureReopen(saved)).toEqual(withAgentFilter(canonical));
      press("1 selected");
      await screen.findByText(scoped ? DENIED : NEEDS_PROJECT);
      expect(lookup).toHaveBeenCalledTimes(scoped ? 1 : 0);
      const secret = /hidden (agent|outer operand)/;
      expect(screen.queryByText(secret)).not.toBeInTheDocument();
      expect(screen.queryByDisplayValue(secret)).not.toBeInTheDocument();
      expect(h.resolveFilterOptions).not.toHaveBeenCalled();
      expect(savedOnSave()).toEqual(withAgentFilter(canonical));
    },
  );

  const WORKFLOW_SOURCES = [
    {
      workflow: "simulation",
      source: "simulation",
      metric: "call_count",
      column: "status",
    },
    {
      workflow: "dataset",
      source: "datasets",
      metric: "row_count",
      column: "cell_status",
    },
  ];
  it.each(WORKFLOW_SOURCES)(
    "gives source-less global and metric filters the $workflow workflow's source",
    async ({ workflow, source, metric, column }) => {
      const current = savedPredicate(column, "not_equals", "failed", {
        colType: "SYSTEM_METRIC",
      });
      const legacyRow = {
        metric_name: column,
        metric_type: "system_metric",
        operator: "contains",
        value: ["completed"],
      };
      const savedFilters = [legacyRow, current];
      const reopened = await captureReopen({
        ...queryWith({
          name: metric,
          type: "system_metric",
          aggregation: "count",
          filters: savedFilters,
        }),
        workflow,
        filters: savedFilters,
      });
      const sourced = [{ column_id: column, source }, { ...current, source }];
      expect(reopened.filters).toMatchObject(sourced);
      expect(reopened.metrics[0].filters).toMatchObject(sourced);
      expect(savedOnSave()).toEqual(reopened);
    },
  );

  it("keeps a span attribute named like the agent alias as a plain filter", async () => {
    const saved = {
      ...queryWith(TRACES),
      filters: [
        savedPredicate("skill_agent", "equals", "custom value", {
          colType: "SPAN_ATTRIBUTE",
          display_name: "Custom agent attribute",
        }),
      ],
    };
    const reopened = await captureReopen(saved);
    expect(reopened).toEqual(saved);
    expect(screen.queryByText("Custom agent attribute")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "1 selected" }),
    ).not.toBeInTheDocument();
  });

  const NUMERIC_VERSION_ROWS = [
    { operator: "greater_than", operand: 3 },
    { operator: "between", operand: [1, 3] },
  ];
  it.each(NUMERIC_VERSION_ROWS)(
    "reads an untyped historical skill_version $operator row as a number",
    async ({ operator, operand }) => {
      const legacyRow = {
        metric_name: "skill_version",
        metric_type: "system_metric",
        operator,
        value: operand,
      };
      const expected = {
        ...queryWith(TRACES),
        filters: [
          savedPredicate("skill_version", operator, operand, {
            colType: "SYSTEM_METRIC",
            filterType: "number",
          }),
        ],
      };
      expect(
        await captureReopen({ ...queryWith(TRACES), filters: [legacyRow] }),
      ).toEqual(expected);
      expect(savedOnSave()).toEqual(expected);
    },
  );

  it.each(
    ["global", "metric"].flatMap((owner) =>
      ["no project", "denied", "dismissed"].map((outcome) => ({
        owner,
        outcome,
      })),
    ),
  )(
    "keeps the saved $owner skill predicate and preview when a new field is $outcome",
    async ({ owner, outcome }) => {
      enableSkillTraces();
      const lookup = spyOnLookup();
      if (outcome === "denied") {
        lookup.mockRejectedValue(DENIAL);
      } else {
        lookup.mockResolvedValue(
          lookupAnswer([{ value: EVAL, label: "Available skill" }]),
        );
      }
      const item = savedPredicate("skill.id", "equals", COLUMN, {
        source: "traces",
        group: 2,
      });
      const metric =
        owner === "metric" ? { ...TRACES, filters: [item] } : TRACES;
      const savedQuery = {
        ...queryWith(metric),
        filters: owner === "global" ? [item] : [],
        project_ids: outcome === "no project" ? [] : [PROJECT],
      };

      await renderBreakdownPreview("line", savedQuery);
      fireEvent.click(screen.getByText("Skill"));
      await pressWhenShown("Skill (Traces)");
      const shown = {
        "no project": NEEDS_PROJECT,
        denied: DENIED,
        dismissed: "Available skill",
      }[outcome];
      const content = await screen.findByText(shown);
      // Ticking a value is not adding it.
      if (outcome === "dismissed") fireEvent.click(content);
      expect(lookup).toHaveBeenCalledTimes(outcome === "no project" ? 0 : 1);
      expect(button("1 selected")).toBeInTheDocument();

      // A click elsewhere drops the draft; the saved filter stays as it was.
      const chart = screen.getByTestId("preview-chart");
      fireEvent.click(chart);
      await waitFor(() =>
        expect(screen.queryByText(shown)).not.toBeInTheDocument(),
      );
      expect(screen.queryByTestId("preview-chart")).toBeInTheDocument();
      expect(h.query.mutate.mock.calls).toHaveLength(1);
      expect(lastPreview()).toEqual(savedQuery);
      expect(savedOnSave()).toEqual(savedQuery);
    },
  );

  // A legacy skill_version alias is held as saved until scoped values
  // replace it, whether it is reopened from its chip or its field.
  const RESELECTION_CASES = [
    { historical: "old label", opener: "chip" },
    { historical: EVAL, opener: "chip" },
    { historical: "old label", opener: "field" },
  ];
  it.each(RESELECTION_CASES)(
    "replaces the held skill_version operand $historical, opened from the $opener, with a picked value",
    async ({ historical, opener }) => {
      enableSkillTraces();
      spyOnLookup().mockResolvedValue(
        lookupAnswer([{ value: EVAL, label: "Observed version" }]),
      );
      const heldQuery = {
        ...queryWith(TRACES),
        project_ids: [PROJECT],
        filters: [
          savedPredicate("skill_version", "equals", historical, {
            colType: "SYSTEM_METRIC",
            source: "traces",
          }),
        ],
      };
      await captureReopen(heldQuery);
      if (opener === "chip") {
        press("1 selected");
      } else {
        fireEvent.click(screen.getByText("Skill version"));
        await pressWhenShown("Skill version (Traces)");
      }
      const observed = await screen.findByRole("checkbox", {
        name: "Observed version",
      });
      // The saved operand is never offered, and nothing is chosen until a
      // value from the lookup is ticked.
      expect(screen.queryByText(historical)).not.toBeInTheDocument();
      expect(button("Add")).toBeDisabled();
      fireEvent.click(observed);
      press("Add");

      const replaced = [
        savedPredicate("skill.version_id", "in", [EVAL], { source: "traces" }),
      ];
      await waitFor(() => expect(lastPreview().filters).toEqual(replaced));
      expect(savedOnSave().filters).toEqual(replaced);
    },
  );

  const EXACT_BOUNDS = [
    { origin: "URL", from: RANGE_START, to: RANGE_END },
    {
      origin: "saved",
      from: "2026-01-01T00:00:00.123450Z",
      to: "2026-01-01T00:00:00.123451Z",
    },
    {
      origin: "saved",
      from: "2026-01-01T00:00:00.123456Z",
      to: "2026-01-02T00:00:00.654321Z",
    },
  ];
  it.each(EXACT_BOUNDS)(
    "keeps $origin bounds $from to $to the same in preview, lookup and Save",
    async ({ origin, from, to }) => {
      enableSkillTraces();
      const lookup = spyOnLookup().mockResolvedValue(
        lookupAnswer([{ value: COLUMN, label: "Refund" }]),
      );
      const savedQuery = queryWith(TRACES);
      savedQuery.filters = [
        savedPredicate("project", "equals", PROJECT, {
          colType: null,
          source: "traces",
        }),
        savedPredicate("skill.id", "equals", COLUMN, { source: "traces" }),
      ];
      const timeRange = { custom_start: from, custom_end: to };
      if (origin === "URL") {
        const search = new URLSearchParams({
          timePreset: "custom",
          ...timeRange,
        });
        window.history.replaceState({}, "", `?${search}`);
      } else {
        savedQuery.time_range = timeRange;
      }

      await renderBreakdownPreview("line", savedQuery);
      expect(lastPreview().time_range).toEqual(timeRange);
      await screen.findByTestId("preview-chart");
      // Confirming the unchanged range in the date picker changes nothing.
      fireEvent.click(screen.getByText(DATE_CHIP));
      const doneButton = await screen.findByRole("button", { name: "Done" });
      expect(doneButton).toBeEnabled();
      fireEvent.click(doneButton);
      await pressWhenShown("1 selected");
      await screen.findByRole("checkbox", { name: "Refund" });
      expect(lookup.mock.lastCall[1].params).toMatchObject({
        project_id: PROJECT,
        from,
        to,
      });
      press("Add");
      expect(screen.queryByTestId("preview-chart")).toBeInTheDocument();
      expect(savedOnSave()).toMatchObject({
        time_range: timeRange,
        filters: savedQuery.filters,
      });
      expect(h.query.mutate.mock.calls).toHaveLength(1);
    },
  );

  it("neither saves nor refreshes with an incomplete custom range in the URL", async () => {
    window.history.replaceState(
      {},
      "",
      `?timePreset=custom&custom_start=${RANGE_START}`,
    );
    openSavedWidget(queryWith(TRACES));
    // The preview says what is missing rather than giving a generic prompt.
    await screen.findByText("Select a valid custom date range.");
    await pressWhenShown("Save");
    expect(h.write.mutateAsync.mock.calls).toHaveLength(0);
    press("Widget actions");
    const refresh = await screen.findByRole("menuitem", {
      name: "Refresh Data",
    });
    expect(refresh).toHaveAttribute("aria-disabled", "true");
    expect(h.query.mutate.mock.calls).toHaveLength(0);
  });

  it("reads agent values under each group's effective load result", async () => {
    enableSkillTraces();
    const lookup = spyOnLookup().mockImplementation((_, config) => {
      const failedOnly = config.params.load_result === "failed";
      const label = failedOnly ? "Failed-only agent" : "Loaded agent";
      return Promise.resolve(lookupAnswer([{ value: "agent", label }]));
    });
    const groupedQuery = queryWith({
      ...TRACES,
      filters: [
        savedPredicate("skill.agent", "in", ["first", "second"], {
          source: "traces",
          group: 2,
        }),
      ],
    });
    groupedQuery.project_ids = [PROJECT];
    groupedQuery.filters = [
      savedPredicate("skill.load_result", "equals", "failed", {
        source: "traces",
      }),
    ];
    await captureReopen(groupedQuery);

    // Globally, loads are pinned to failed ones, which resolve no version.
    openFieldPicker("global");
    const agentField = await screen.findByRole("button", {
      name: "Skill agent (Traces)",
    });
    expect(
      screen.queryByRole("button", { name: "Skill version (Traces)" }),
    ).not.toBeInTheDocument();
    fireEvent.click(agentField);
    await tickWhenShown("Failed-only agent");
    press("Add");
    // The metric's own group 2 pins no load result, so it reads loaded ones.
    press("2 selected");
    await screen.findByRole("checkbox", { name: "Loaded agent" });
    const loadResults = lookup.mock.calls.map(
      ([, config]) => config.params.load_result ?? "loaded",
    );
    expect(loadResults).toEqual(["failed", "loaded"]);
  });

  it("reopens a legacy project key, correlation group, scalar and blank agent unchanged", async () => {
    const skillId = savedPredicate("skill.id", "equals", COLUMN, {
      source: "traces",
      group: 7,
    });
    const blankAgent = savedPredicate("skill.agent", "equals", "", {
      source: "traces",
      group: 7,
    });
    const { project_ids: _projectIds, ...widgetQuery } = queryWith({
      ...TRACES,
      filters: [blankAgent],
    });
    widgetQuery.filters = [skillId, PROJECT_FILTER];
    // Older widgets saved the project bound as camelCase projectIds.
    const saved = { ...widgetQuery, projectIds: [PROJECT] };
    expect(await captureReopen(saved)).toEqual({
      ...widgetQuery,
      project_ids: [PROJECT],
    });
  });

  it("reads no skill values and offers no skill field while skill traces are off", async () => {
    skillTracesFlag.setSkillTracesOverride(false);
    const lookup = spyOnLookup().mockResolvedValue(
      lookupAnswer([{ value: COLUMN, label: "Refund" }]),
    );
    await captureReopen({
      ...queryWith(TRACES),
      project_ids: [PROJECT],
      filters: [
        savedPredicate("skill.id", "equals", COLUMN, { source: "traces" }),
      ],
    });

    // The saved filter keeps its chip, but its values are not read.
    press("1 selected");
    await screen.findByText("Skill values are unavailable.");

    openFieldPicker("global");
    await screen.findByPlaceholderText("Search filter attributes...");
    expect(
      screen.queryByRole("button", { name: "Skill (Traces)" }),
    ).not.toBeInTheDocument();
    const valueReads = lookup.mock.calls.filter(
      ([path]) => path === "/model-hub/skills/filter-values/",
    );
    expect(valueReads).toHaveLength(0);
  });
});

describe("saved WidgetEditor actual reopen payload", () => {
  it.each(["avg", "count", "count_distinct"])(
    "preserves the requested text annotation operation %s on reopen",
    async (aggregation) => {
      const metric = {
        id: LABEL,
        name: "Comment",
        display_name: "Comment",
        label_id: LABEL,
        type: "annotation_metric",
        source: "both",
        output_type: "text",
        aggregation,
      };
      const saved = queryWith({
        ...metric,
        allowedAggregations: ["count", "count_distinct"],
      });
      expect(await captureReopen(saved)).toEqual(queryWith(metric));
    },
  );

  it.each(["snake", "camel"])(
    "retains recorded numeric annotation identity, types and filters (%s)",
    async (style) => {
      const saved = structuredClone(SAVED_NUMERIC);
      if (style === "camel") {
        saved.metrics = saved.metrics.map(camelItem);
        saved.breakdowns = saved.breakdowns.map(camelItem);
      }
      expect(await captureReopen(saved)).toEqual(SAVED_NUMERIC);
    },
  );

  const metricCases = [
    {
      title: "simulation eval with config and output key",
      saved: {
        id: "m0",
        name: EVAL,
        display_name: "Eval display",
        property_id: `eval_template:${EVAL}`,
        type: "eval_metric",
        source: "simulation",
        aggregation: "pass_rate",
        output_type: "PASS_FAIL",
        eval_key: "eval-empathy",
        config_id: EVAL,
      },
      expected: {
        id: EVAL,
        name: EVAL,
        display_name: "Eval display",
        property_id: `eval_template:${EVAL}`,
        type: "eval_metric",
        source: "simulation",
        aggregation: "pass_rate",
        output_type: "PASS_FAIL",
        eval_key: "eval-empathy",
        config_id: EVAL,
      },
    },
    {
      title: "dataset eval config routing",
      saved: {
        id: "m0",
        name: EVAL,
        display_name: "Dataset eval",
        property_id: `eval_template:${EVAL}`,
        type: "eval_metric",
        source: "datasets",
        aggregation: "avg",
        output_type: "SCORE",
        config_id: EVAL,
      },
      expected: {
        id: EVAL,
        name: EVAL,
        display_name: "Dataset eval",
        property_id: `eval_template:${EVAL}`,
        type: "eval_metric",
        source: "datasets",
        aggregation: "avg",
        output_type: "SCORE",
        config_id: EVAL,
      },
    },
    {
      title: "dataset boolean column identity",
      saved: {
        id: "m0",
        name: "Column display",
        column_id: COLUMN,
        display_name: "Column display",
        property_id: `dataset_column:${COLUMN}`,
        type: "custom_column",
        source: "datasets",
        aggregation: "true_rate",
        data_type: "boolean",
      },
      expected: {
        id: COLUMN,
        name: COLUMN,
        column_id: COLUMN,
        display_name: "Column display",
        property_id: `dataset_column:${COLUMN}`,
        type: "custom_column",
        source: "datasets",
        aggregation: "true_rate",
        data_type: "boolean",
      },
    },
    {
      title: "opaque numeric attribute key and explicit map family",
      saved: {
        id: "m0",
        name: "Attribute display",
        attribute_key: ATTRIBUTE,
        display_name: "Attribute display",
        property_id: `custom_attribute:${ATTRIBUTE}`,
        type: "custom_attribute",
        source: "traces",
        aggregation: "sum",
        attribute_type: "number",
        data_type: "string",
      },
      expected: {
        id: ATTRIBUTE,
        name: ATTRIBUTE,
        attribute_key: ATTRIBUTE,
        display_name: "Attribute display",
        property_id: `custom_attribute:${ATTRIBUTE}`,
        type: "custom_attribute",
        source: "traces",
        aggregation: "sum",
        attribute_type: "number",
      },
    },
    {
      title: "legacy system semantic name rather than m0 alias",
      saved: {
        id: "m0",
        name: "latency",
        display_name: "Latency",
        property_id: "system_attribute:traces:latency",
        type: "system_metric",
        source: "traces",
        aggregation: "avg",
        filters: [PROJECT_FILTER],
      },
      expected: {
        id: "latency",
        name: "latency",
        display_name: "Latency",
        property_id: "system_attribute:traces:latency",
        type: "system_metric",
        source: "traces",
        aggregation: "avg",
        filters: [PROJECT_FILTER],
      },
    },
  ];
  it.each(
    metricCases.flatMap((item) =>
      ["snake", "camel"].map((style) => ({ ...item, style })),
    ),
  )("preserves $title ($style)", async ({ saved, expected, style }) => {
    const wire = queryWith(
      style === "camel" ? camelItem(saved) : structuredClone(saved),
    );
    expect(await captureReopen(wire)).toEqual(queryWith(expected));
  });

  it.each(["snake", "camel"])(
    "retains eval breakdown output/config/key routing (%s)",
    async (style) => {
      const breakdown = {
        name: EVAL,
        display_name: "Eval choice",
        property_id: `eval_template:${EVAL}`,
        type: "eval_metric",
        source: "traces",
        output_type: "CHOICE",
        config_id: EVAL,
        eval_key: "eval-choice",
      };
      const expected = queryWith(TRACES, [breakdown]);
      const wire = queryWith(TRACES, [
        style === "camel" ? camelItem(breakdown) : breakdown,
      ]);
      expect(await captureReopen(structuredClone(wire))).toEqual(expected);
    },
  );

  // This checks conservation of retained saved bindings, not picker eligibility
  // or support for a new joined-breakdown adapter combination.
  it.each(
    [
      {
        title: "attribute",
        breakdown: {
          name: ATTRIBUTE,
          display_name: "Attribute",
          property_id: `custom_attribute:${ATTRIBUTE}`,
          type: "custom_attribute",
          source: "traces",
          attribute_key: ATTRIBUTE,
          attribute_type: "boolean",
        },
      },
      {
        title: "column",
        breakdown: {
          name: COLUMN,
          display_name: "Column",
          property_id: `dataset_column:${COLUMN}`,
          type: "custom_column",
          source: "datasets",
          column_id: COLUMN,
          data_type: "boolean",
        },
      },
    ].flatMap((item) =>
      ["snake", "camel"].map((style) => ({ ...item, style })),
    ),
  )(
    "retains typed $title breakdown routing ($style)",
    async ({ breakdown, style }) => {
      const metric = {
        id: "row_count",
        name: "row_count",
        display_name: "Rows",
        type: "system_metric",
        source: "datasets",
        aggregation: "count",
      };
      const expected = queryWith(
        breakdown.source === "datasets" ? metric : TRACES,
        [breakdown],
      );
      const saved = structuredClone(expected);
      saved.breakdowns = [style === "camel" ? camelItem(breakdown) : breakdown];
      expect(await captureReopen(saved)).toEqual(expected);
    },
  );

  it("retains legacy attribute breakdown wire without adding an identifier field", async () => {
    const saved = queryWith(TRACES, [
      {
        name: ATTRIBUTE,
        display_name: "Attribute",
        property_id: `custom_attribute:${ATTRIBUTE}`,
        type: "custom_attribute",
        source: "traces",
        attribute_type: "number",
      },
    ]);
    expect(await captureReopen(structuredClone(saved))).toEqual(saved);
  });

  it("retains legacy column breakdown wire without adding an identifier field", async () => {
    const saved = queryWith(TRACES, [
      {
        name: COLUMN,
        display_name: "Column",
        property_id: `dataset_column:${COLUMN}`,
        type: "custom_column",
        source: "datasets",
      },
    ]);
    expect(await captureReopen(structuredClone(saved))).toEqual(saved);
  });
});

describe("restoreWidgetQueryItem typed saved contract", () => {
  it("restores text capabilities without rewriting a legacy Average request", () => {
    const item = freeze({
      name: LABEL,
      type: "annotation_metric",
      output_type: "text",
      aggregation: "avg",
    });
    expect(editor.restoreWidgetQueryItem(item)).toMatchObject({
      allowedAggregations: ["count", "count_distinct"],
      aggregation: "avg",
    });
  });
  const cases = [
    {
      type: "annotation_metric",
      key: "label_id",
      identity: LABEL,
      output_type: "numeric",
      dataType: "number",
      frontendType: "annotation",
    },
    {
      type: "annotation_metric",
      key: "label_id",
      identity: LABEL,
      output_type: "text",
      dataType: "string",
      frontendType: "annotation",
    },
    {
      type: "eval_metric",
      key: "name",
      identity: EVAL,
      output_type: "PASS_FAIL",
      dataType: "string",
      frontendType: "eval_metric",
    },
    {
      type: "custom_column",
      key: "column_id",
      identity: COLUMN,
      data_type: "boolean",
      dataType: "boolean",
      frontendType: "custom_column",
    },
    {
      type: "custom_attribute",
      key: "attribute_key",
      identity: ATTRIBUTE,
      attribute_type: "number",
      data_type: "string",
      dataType: "number",
      frontendType: "custom_attribute",
    },
    {
      type: "system_metric",
      key: "name",
      identity: "latency",
      data_type: "number",
      dataType: "number",
      frontendType: "system",
    },
  ];
  it.each(
    cases.flatMap((item) =>
      ["snake", "camel"].map((style) => ({ ...item, style })),
    ),
  )(
    "restores $type/$dataType without mutating the $style saved item",
    ({ key, identity, dataType, frontendType, style, ...fields }) => {
      const { type, output_type, data_type, attribute_type } = fields;
      const item = {
        id: "m0",
        name: "Backend name fallback",
        display_name: "Display only",
        type,
        [key]: identity,
        ...(output_type && { output_type }),
        ...(data_type && { data_type }),
        ...(attribute_type && { attribute_type }),
        aggregation: "count",
        filters: [structuredClone(PROJECT_FILTER)],
      };
      const saved = freeze(style === "camel" ? camelItem(item) : item);
      const original = structuredClone(saved);
      const result = editor.restoreWidgetQueryItem(saved, "datasets", "string");
      expect(result).toMatchObject({
        id: identity,
        name: "Display only",
        type: frontendType,
        source: "datasets",
        dataType,
        aggregation: "count",
        filters: original.filters,
      });
      if (output_type) expect(result.outputType).toBe(output_type);
      if (type === "custom_column")
        expect(result.columnDataType).toBe("boolean");
      expect(
        editor.restoreWidgetQueryItem(saved, "datasets", "string"),
      ).toEqual(result);
      expect(saved).toEqual(original);
    },
  );

  it("restores id-only annotation with a separate displayName", () => {
    expect(
      editor.restoreWidgetQueryItem({
        id: LABEL,
        displayName: "Old label",
        type: "annotation_metric",
        output_type: "star",
      }),
    ).toMatchObject({
      id: LABEL,
      name: "Old label",
      outputType: "star",
      source: "traces",
      dataType: "number",
    });
  });

  it("does not infer or repair an identity from property_id", () => {
    const saved = freeze({
      id: "m0",
      name: "explicit-name",
      label_id: "explicit-label",
      property_id: `annotation:${LABEL}`,
      display_name: "Display only",
      type: "annotation_metric",
      source: "both",
      output_type: "numeric",
    });
    expect(editor.restoreWidgetQueryItem(saved)).toMatchObject({
      id: "explicit-label",
      registryId: `annotation:${LABEL}`,
      name: "Display only",
      source: "both",
    });
    expect(
      editor.restoreWidgetQueryItem({
        type: "system_metric",
        property_id: "system_attribute:traces:latency",
        display_name: "Display only",
      }).id,
    ).toBeUndefined();
  });

  it("keeps explicit sources and caller datatype fallbacks for legacy items", () => {
    expect(
      editor.restoreWidgetQueryItem(
        { name: "status", type: "system_metric", source: "simulation" },
        "datasets",
        "string",
      ),
    ).toMatchObject({ id: "status", source: "simulation", dataType: "string" });
    expect(
      editor.restoreWidgetQueryItem({ name: "latency", type: "system_metric" }),
    ).toMatchObject({ id: "latency", source: "traces", dataType: "number" });
  });

  it.each(["annotation_metric", "eval_metric"])(
    "does not invent an output type for legacy %s",
    (type) => {
      expect(
        editor.restoreWidgetQueryItem(
          { name: LABEL, type, data_type: "number" },
          "traces",
          "string",
        ),
      ).toMatchObject({ dataType: "number", outputType: undefined });
      expect(
        editor.restoreWidgetQueryItem(
          { name: LABEL, type },
          "traces",
          "string",
        ),
      ).toMatchObject({ dataType: "string", outputType: undefined });
    },
  );
});

async function renderBreakdownPreview(chartType, queryConfig = SAVED_NUMERIC) {
  await captureReopen(queryConfig, chartType);
  const response = {
    data: {
      result: {
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
        query_completed_at: "2026-07-09T01:00:00Z",
        metrics: queryConfig.metrics.map((metric, index) => ({
          ...metric,
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          series: [
            {
              name: "A",
              data: [{ timestamp: "2026-07-09T00:00:00Z", value: index + 1 }],
            },
          ],
        })),
      },
    },
  };
  act(() => h.query.mutate.mock.calls[0][1].onSuccess(response));
}

it("uses the same breakdown hue for the editor plot and legend", async () => {
  await renderBreakdownPreview("line");
  const colors = JSON.parse(
    (await screen.findByTestId("preview-chart")).dataset.colors,
  );
  expect(colors[0]).toBe(palette("light").data[1]);
  expect(colors[1]).not.toBe(colors[0]);
  expect(
    JSON.parse(screen.getByTestId("preview-legend").dataset.colors),
  ).toEqual(colors);
});

it("paints each horizontal preview bar with its legend dot color", async () => {
  await renderBreakdownPreview("bar");
  const fillColors = SAVED_NUMERIC.metrics.map((metric) => {
    const name = `${metric.name} / A (${metric.aggregation})`;
    const label = screen.getByTitle(name);
    const fill = label.nextElementSibling.firstElementChild.firstElementChild;
    const dot = screen
      .getAllByText(name)
      .find((node) =>
        node.matches(".MuiTypography-caption"),
      ).previousElementSibling;
    const color = getComputedStyle(fill).backgroundColor;
    expect(color).toBe(getComputedStyle(dot).backgroundColor);
    return color;
  });
  expect(new Set(fillColors).size).toBe(2);
});

it("keeps the editor's inline loading shell while the dashboard is loading", () => {
  h.dashboard = null;
  h.dashboardLoading = true;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <WidgetEditorView />
    </QueryClientProvider>,
  );
  expect(
    screen.queryByText("Looking for this dashboard…"),
  ).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
});

describe("saved WidgetEditor granularity preservation", () => {
  it.each([
    ["7D", "hour"],
    ["3M", "day"],
    ["6h", "hour"],
    ["30m", "hour"],
  ])(
    "preserves saved %s/%s granularity on reopen without overwriting it",
    async (preset, granularity) => {
      const reopened = await captureReopen(
        {
          ...queryWith(TRACES),
          time_range: { preset },
          granularity,
        },
        "line",
      );
      expect(reopened.granularity).toBe(granularity);
    },
  );

  it("keeps saved 7D/hour granularity when saving without changing preset", async () => {
    await captureReopen(
      {
        ...queryWith(TRACES),
        time_range: { preset: "7D" },
        granularity: "hour",
      },
      "line",
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.write.mutateAsync).toHaveBeenCalled());
    const savedConfig =
      h.write.mutateAsync.mock.lastCall[0].data.query_config;
    expect(savedConfig.granularity).toBe("hour");
  });

  it("applies preset default granularity when the user picks a different preset pill", async () => {
    await captureReopen(
      {
        ...queryWith(TRACES),
        time_range: { preset: "7D" },
        granularity: "hour",
      },
      "line",
    );
    const beforeCalls = h.query.mutate.mock.calls.length;
    fireEvent.click(screen.getByText("30 mins"));
    await waitFor(
      () =>
        expect(h.query.mutate.mock.calls.length).toBeGreaterThan(beforeCalls),
      { timeout: 2500 },
    );
    const nextConfig = h.query.mutate.mock.lastCall[0].queryConfig;
    expect(nextConfig.granularity).toBe("minute");
  });
});
