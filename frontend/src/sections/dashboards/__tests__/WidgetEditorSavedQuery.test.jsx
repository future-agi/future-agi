import { palette } from "src/theme/palette";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { setSkillTracesOverride } from "src/sections/skills/runtime/skillTracesFlag";
import { act, cleanup, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import WidgetEditorView, * as editor from "../WidgetEditorView";

const h = vi.hoisted(() => ({
  dashboard: null,
  query: { mutate: vi.fn(), reset: vi.fn() },
  write: { mutate: vi.fn(), mutateAsync: vi.fn() },
  genericResolver: vi.fn(() => ({ options: [] })),
  catalog: {
    metrics: [],
    isLoading: false,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
  },
  agents: { data: [] },
  inventory: { filteredAttributes: [], inventoryControlProps: {} },
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardDetail: () => ({ data: h.dashboard, isLoading: false }),
  useDashboardQuery: () => h.query,
  useCreateWidget: () => h.write,
  useUpdateWidget: () => h.write,
  useDeleteWidget: () => h.write,
  useSimulationAgents: () => h.agents,
  usePropertyCatalog: () => h.catalog,
  useLegacyDashboardMetricsPaginated: () => h.catalog,
  isPropertyCatalogNotReadyError: () => false,
}));
vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useParams: () => ({ dashboardId: "dashboard", widgetId: "saved-widget" }),
  useNavigate: () => vi.fn(),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace", isReady: true }),
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => ({ authenticated: true, user: { id: "reader" } }) }));
vi.mock("src/contexts/OrganizationContext", () => ({ useOrganization: () => ({ currentOrganizationId: "org", isReady: true }) }));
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
  useResolvedFilterOptions: h.genericResolver,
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

function renderSavedWidget(queryConfig, chartType = "table") {
  h.dashboard = freeze({
    id: "dashboard",
    name: "Saved identities",
    workspace: "workspace",
    widgets: [
      {
        id: "saved-widget",
        name: "Saved identity widget",
        query_config: queryConfig,
        chart_config: { chart_type: chartType },
      },
    ],
  });
  render(<QueryClientProvider client={new QueryClient()}><WidgetEditorView /></QueryClientProvider>);
}

async function captureReopen(queryConfig, chartType = "table") {
  const original = structuredClone(queryConfig);
  renderSavedWidget(queryConfig, chartType);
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

beforeEach(() => {
  vi.clearAllMocks();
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
  setSkillTracesOverride(null);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("saved WidgetEditor actual reopen payload", () => {
  const project = PROJECT_FILTER.filter_config.filter_value[0];
  const start = "2026-01-01T00:00:00.000Z";
  const end = "2026-01-02T00:00:00.000Z";
  it.each(["global", "metric"].flatMap((entry) => [
    [entry, "Skill", "skill.name", "skill.id", COLUMN, "Refund"],
    [entry, "Skill version", "skill.version_id", "skill.version_id", EVAL, "Refund v3"],
    [entry, "Skill agent", "skill.agent", "skill.agent", "", "Unnamed agent"],
  ]))("selects %s %s through the scoped runtime read and saves its value", async (entry, name, field, column, value, label) => {
    setSkillTracesOverride(true);
    const get = vi.spyOn(axios, "get").mockResolvedValue({ data: { result: { values: [{ value, label: value === "" ? "" : label }] } } });
    const perMetric = entry === "metric";
    const saved = queryWith(perMetric ? { ...TRACES, filters: [PROJECT_FILTER] } : TRACES);
    saved.time_range = { custom_start: start, custom_end: end };
    saved.project_ids = perMetric ? [project, EVAL] : [project];
    if (perMetric) saved.metrics.push({ ...TRACES, filters: [{ ...PROJECT_FILTER, filter_config: { ...PROJECT_FILTER.filter_config, filter_value: [EVAL] } }] });
    await captureReopen(saved);
    expect(get).not.toHaveBeenCalled();
    fireEvent.click(perMetric ? screen.getAllByRole("button", { name: "Add filter to this metric" })[0] : screen.getByText("Filter", { selector: ".filter-section-title" }));
    fireEvent.click(await screen.findByRole("button", { name: `${name} (Traces)` }));
    fireEvent.click(await screen.findByRole("checkbox", { name: label }));
    fireEvent.click(screen.getByRole("button", { name: "Add", exact: true }));
    // The value chip shows the label the lookup returned for the chosen value.
    expect(screen.getByRole("button", { name: label })).toBeInTheDocument();
    expect(get).toHaveBeenCalledTimes(1);
    expect(get).toHaveBeenCalledWith("/model-hub/skills/filter-values/", expect.objectContaining({
      headers: { "X-Organization-Id": "org", "X-Workspace-Id": "workspace" },
      params: { field, project_id: project, from: start, to: end, limit: 10 },
    }));
    expect(h.genericResolver).not.toHaveBeenCalled();
    const expected = structuredClone(saved);
    (perMetric ? expected.metrics[0].filters : expected.filters).push({ column_id: column, source: "traces", filter_config: {
      col_type: "SKILL", filter_type: "text", filter_op: "in", filter_value: [value],
    } });
    await waitFor(() => expect(h.query.mutate.mock.lastCall[0].queryConfig).toEqual(expected), { timeout: 2500 });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.write.mutateAsync.mock.lastCall[0].data.query_config).toEqual(expected);
  });

  it.each(["global", "metric"].flatMap((owner) => [
    [owner, "nested", true], [owner, "canonical alias", false], [owner, "flattened alias", true],
    [owner, "native alias", false], [owner, "implicit trace alias", false],
  ]))("reopens %s %s without disclosing the saved agent", async (owner, shape, scoped) => {
    setSkillTracesOverride(true);
    const get = vi.spyOn(axios, "get").mockRejectedValue({ statusCode: 403, code: "permission_denied" });
    const nested = shape === "nested";
    const canonical = {
      column_id: nested ? "skill.agent" : "skill_agent", ...(shape !== "implicit trace alias" && { source: "traces" }), ...(nested && { group: 4 }),
      filter_config: { col_type: nested ? "SKILL" : shape === "native alias" ? "NORMAL" : "SYSTEM_METRIC", filter_type: "text", filter_op: "equals", filter_value: "hidden agent" },
    };
    const stored = !nested && shape !== "flattened alias" ? canonical : {
      metric_name: canonical.column_id, metric_type: "system_metric", operator: "equal_to", source: "traces",
      value: nested ? "hidden outer operand" : "hidden agent", ...(nested && { canonical_filter: canonical }),
    };
    const metric = shape === "implicit trace alias" ? { ...TRACES, source: "both" } : TRACES;
    const query = (item) => ({ ...queryWith(owner === "metric" ? { ...metric, filters: [item] } : metric),
      filters: owner === "global" ? [item] : [], project_ids: scoped ? [project] : [] });
    const saved = query(stored);
    if (shape === "implicit trace alias") saved.workflow = "simulation";
    expect(await captureReopen(saved)).toEqual(query(canonical));
    fireEvent.click(screen.getByRole("button", { name: "1 selected" }));
    await screen.findByText(scoped ? "You cannot view skill values for this project." : "Select one observability project to see skill values.");
    expect(get).toHaveBeenCalledTimes(scoped ? 1 : 0);
    expect(screen.queryByText(/hidden agent|hidden outer operand/)).toBeNull();
    expect(screen.queryByDisplayValue(/hidden agent|hidden outer operand/)).toBeNull();
    expect(h.genericResolver).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.write.mutateAsync.mock.lastCall[0].data.query_config).toEqual(query(canonical));
  });

  it.each([
    ["simulation", "simulation", "call_count", "status"],
    ["dataset", "datasets", "row_count", "cell_status"],
  ])(
    "restores source-less global and metric filters from the %s workflow",
    async (workflow, source, metric, column) => {
      const canonical = {
        column_id: column,
        filter_config: {
          col_type: "SYSTEM_METRIC",
          filter_type: "text",
          filter_op: "not_equals",
          filter_value: "failed",
        },
      };
      const filters = [
        {
          metric_name: column,
          metric_type: "system_metric",
          operator: "contains",
          value: ["completed"],
        },
        canonical,
      ];
      const saved = queryWith({
        name: metric,
        type: "system_metric",
        aggregation: "count",
        filters,
      });
      const reopened = await captureReopen({ ...saved, workflow, filters });
      const expected = [
        { column_id: column, source },
        { ...canonical, source },
      ];
      expect(reopened.filters).toMatchObject(expected);
      expect(reopened.metrics[0].filters).toMatchObject(expected);
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      expect(h.write.mutateAsync.mock.lastCall[0].data.query_config).toEqual(
        reopened,
      );
    },
  );

  it("keeps an explicit span attribute distinct from the same-named native skill alias", async () => {
    const saved = { ...queryWith(TRACES), filters: [{ column_id: "skill_agent", display_name: "Custom agent attribute",
      filter_config: { col_type: "SPAN_ATTRIBUTE", filter_type: "text", filter_op: "equals", filter_value: "custom value" } }] };
    expect(await captureReopen(saved)).toEqual(saved);
    expect(screen.getByText("Custom agent attribute")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "1 selected" })).toBeNull();
  });

  it.each([["greater_than", 3], ["between", [1, 3]]])("infers number for an untyped historical skill_version %s", async (operator, value) => {
    const stored = { metric_name: "skill_version", metric_type: "system_metric", operator, value };
    const expected = { ...queryWith(TRACES), filters: [{ column_id: "skill_version", filter_config: {
      col_type: "SYSTEM_METRIC", filter_type: "number", filter_op: operator, filter_value: value,
    } }] };
    expect(await captureReopen({ ...queryWith(TRACES), filters: [stored] })).toEqual(expected);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.write.mutateAsync.mock.lastCall[0].data.query_config).toEqual(expected);
  });

  it.each(["global", "metric"].flatMap((owner) => ["no project", "denied", "dismissed"].map((result) => [owner, result])))(
    "preserves the %s predicate and preview when field replacement is %s", async (owner, result) => {
      setSkillTracesOverride(true);
      const get = vi.spyOn(axios, "get");
      if (result === "denied") get.mockRejectedValue({ statusCode: 403, code: "permission_denied" });
      else get.mockResolvedValue({ data: { result: { values: [{ value: EVAL, label: "Available skill" }] } } });
      const item = { column_id: "skill.id", source: "traces", group: 2, filter_config: {
        col_type: "SKILL", filter_type: "text", filter_op: "equals", filter_value: COLUMN,
      } };
      const saved = queryWith(owner === "metric" ? { ...TRACES, filters: [item] } : TRACES);
      if (owner === "global") saved.filters = [item];
      if (result !== "no project") saved.project_ids = [project];
      await renderBreakdownPreview("line", saved);
      fireEvent.click(screen.getByText("Skill", { exact: true }));
      fireEvent.click(await screen.findByRole("button", { name: "Skill (Traces)" }));
      const message = { "no project": "Select one observability project to see skill values.", denied: "You cannot view skill values for this project.", dismissed: "Available skill" }[result];
      const choice = await screen.findByText(message);
      if (result === "dismissed") fireEvent.click(choice);
      expect(get).toHaveBeenCalledTimes(result === "no project" ? 0 : 1);
      expect(screen.getByRole("button", { name: "1 selected" })).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("preview-chart"));
      await waitFor(() => expect(screen.queryByText(message)).toBeNull());
      expect(screen.getByTestId("preview-chart")).toBeInTheDocument();
      expect(h.query.mutate).toHaveBeenCalledOnce();
      expect(h.query.mutate.mock.lastCall[0].queryConfig).toEqual(saved);
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      expect(h.write.mutateAsync.mock.lastCall[0].data.query_config).toEqual(saved);
    },
  );

  it.each([["old label", "chip"], [EVAL, "chip"], ["old label", "field"]])("previews explicit scoped reselection of %s via the %s", async (historical, opener) => {
    setSkillTracesOverride(true);
    vi.spyOn(axios, "get").mockResolvedValue({ data: { result: { values: [{ value: EVAL, label: "Observed version" }] } } });
    const saved = { ...queryWith(TRACES), project_ids: [project], filters: [{ column_id: "skill_version", source: "traces",
      filter_config: { col_type: "SYSTEM_METRIC", filter_type: "text", filter_op: "equals", filter_value: historical } }] };
    await captureReopen(saved);
    if (opener === "field") {
      fireEvent.click(screen.getByText("Skill version", { exact: true }));
      fireEvent.click(await screen.findByRole("button", { name: "Skill version (Traces)" }));
    } else fireEvent.click(screen.getByRole("button", { name: "1 selected" }));
    const version = await screen.findByRole("checkbox", { name: "Observed version" });
    expect(screen.queryByText(historical)).toBeNull();
    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
    fireEvent.click(version);
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    const expected = [{ column_id: "skill.version_id", source: "traces",
      filter_config: { col_type: "SKILL", filter_type: "text", filter_op: "in", filter_value: [EVAL] } }];
    await waitFor(() => expect(h.query.mutate.mock.lastCall[0].queryConfig.filters).toEqual(expected));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.write.mutateAsync.mock.lastCall[0].data.query_config.filters).toEqual(expected);
  });

  it.each([
    ["URL", start, end],
    ["saved", "2026-01-01T00:00:00.123450Z", "2026-01-01T00:00:00.123451Z"],
    ["saved", "2026-01-01T00:00:00.123456Z", "2026-01-02T00:00:00.654321Z"],
  ])("keeps %s bounds %s to %s identical in preview, scoped lookup and Save", async (origin, from, to) => {
    setSkillTracesOverride(true);
    const get = vi.spyOn(axios, "get").mockResolvedValue({ data: { result: { values: [{ value: COLUMN, label: "Refund" }] } } });
    const saved = queryWith(TRACES);
    saved.filters = [
      { column_id: "project", source: "traces", filter_config: { filter_type: "text", filter_op: "equals", filter_value: project } },
      { column_id: "skill.id", source: "traces", filter_config: { col_type: "SKILL", filter_type: "text", filter_op: "equals", filter_value: COLUMN } },
    ];
    const time_range = { custom_start: from, custom_end: to };
    if (origin === "URL") window.history.replaceState({}, "", `?${new URLSearchParams({ timePreset: "custom", ...time_range })}`);
    else saved.time_range = time_range;
    await renderBreakdownPreview("line", saved);
    expect(h.query.mutate.mock.lastCall[0].queryConfig.time_range).toEqual(time_range);
    await screen.findByTestId("preview-chart");
    fireEvent.click(screen.getByText(/^[A-Za-z]{3} \d{2} - [A-Za-z]{3} \d{2}$/));
    const done = await screen.findByRole("button", { name: "Done" });
    expect(done).toBeEnabled();
    fireEvent.click(done);
    fireEvent.click(await screen.findByRole("button", { name: "1 selected" }));
    await screen.findByRole("checkbox", { name: "Refund" });
    expect(get.mock.lastCall[1].params).toMatchObject({ project_id: project, from, to });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(screen.getByTestId("preview-chart")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.write.mutateAsync.mock.lastCall[0].data.query_config).toMatchObject({ time_range, filters: saved.filters });
    expect(h.query.mutate).toHaveBeenCalledOnce();
  });

  it("does not save or refresh with an incomplete custom override", async () => {
    window.history.replaceState({}, "", `?timePreset=custom&custom_start=${start}`);
    renderSavedWidget(queryWith(TRACES));
    // The preview names what is missing instead of a generic prompt.
    expect(await screen.findByText("Select a valid custom date range.")).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Save" }));
    expect(h.write.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Widget actions" }));
    expect(await screen.findByRole("menuitem", { name: "Refresh Data" })).toHaveAttribute("aria-disabled", "true");
    expect(h.query.mutate).not.toHaveBeenCalled();
  });

  it("uses the effective load result per group for field choices and agent lookups", async () => {
    setSkillTracesOverride(true);
    const get = vi.spyOn(axios, "get").mockImplementation((_, { params }) => Promise.resolve({ data: { result: { values: [
      { value: "agent", label: params.load_result === "failed" ? "Failed-only agent" : "Loaded agent" },
    ] } } }));
    const local = { column_id: "skill.agent", group: 2, source: "traces", filter_config: {
      col_type: "SKILL", filter_type: "text", filter_op: "in", filter_value: ["first", "second"],
    } };
    const saved = queryWith({ ...TRACES, filters: [local] });
    saved.project_ids = [project];
    saved.filters = [{ column_id: "skill.load_result", source: "traces", filter_config: {
      col_type: "SKILL", filter_type: "text", filter_op: "equals", filter_value: "failed",
    } }];
    await captureReopen(saved);
    fireEvent.click(screen.getByText("Filter", { selector: ".filter-section-title" }));
    expect(await screen.findByRole("button", { name: "Skill agent (Traces)" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Skill version (Traces)" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Skill agent (Traces)" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: "Failed-only agent" }));
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    fireEvent.click(screen.getByRole("button", { name: "2 selected" }));
    await screen.findByRole("checkbox", { name: "Loaded agent" });
    expect(get.mock.calls.map(([, { params }]) => params.load_result ?? "loaded")).toEqual(["failed", "loaded"]);
  });

  it("preserves a saved project bound, correlation group, scalar and blank agent on reopen", async () => {
    const filter = { column_id: "skill.id", group: 7, source: "traces", filter_config: { col_type: "SKILL", filter_type: "text", filter_op: "equals", filter_value: COLUMN } };
    const saved = queryWith({ ...TRACES, filters: [{ ...filter, column_id: "skill.agent", filter_config: { ...filter.filter_config, filter_value: "" } }] });
    saved.filters = [filter, PROJECT_FILTER];
    delete saved.project_ids;
    saved.projectIds = [project];
    const { projectIds, ...rest } = saved;
    expect(await captureReopen(saved)).toEqual({ ...rest, project_ids: projectIds });
  });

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

async function renderBreakdownPreview(chartType, config = SAVED_NUMERIC) {
  await captureReopen(config, chartType);
  const response = {
    data: {
      result: {
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
        query_completed_at: "2026-07-09T01:00:00Z",
        metrics: config.metrics.map((metric, index) => ({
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
