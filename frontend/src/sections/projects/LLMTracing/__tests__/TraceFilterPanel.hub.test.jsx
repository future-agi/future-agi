import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setSkillTracesOverride } from "src/sections/skills/runtime/skillTracesFlag";
import TraceFilterPanel, {
  aiSchemaAccepts,
  buildQueryPropertyEntries,
  designedPickerProperties,
  propertySearchMatches,
  queryTokenFieldMap,
} from "../TraceFilterPanel";

// What the Insights hub asks of the shared filter panel: Clear all only once
// a row is a whole filter, an empty value that opens the property picker,
// value-list operators that read "is" / "is one of", the Basic or Query
// choice kept, and the live match count in the footer.

const propertyCatalogMock = vi.hoisted(() => vi.fn());
const filterValuesMock = vi.hoisted(() => vi.fn());
const exactAttributeMock = vi.hoisted(() => vi.fn());

vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => ({ parseQuery: vi.fn(), loading: false, error: null }),
}));
vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useDashboardFilterValues: filterValuesMock,
  useLegacyDashboardMetricsPaginated: filterValuesMock,
  usePropertyCatalog: propertyCatalogMock,
}));
vi.mock("../useExactTraceAttributeProperties", () => ({
  useExactTraceAttributeProperties: exactAttributeMock,
}));

const idle = {
  metrics: [],
  values: [],
  data: { pages: [] },
  categoryCounts: null,
  categoryCountsExact: false,
  legacyFallbackRequired: false,
  error: null,
  isLoading: false,
  isFetching: false,
  isError: false,
  isSuccess: true,
  hasNextPage: false,
  isFetchingNextPage: false,
  isFetchNextPageError: false,
  cursorChainStopped: false,
  queryReadState: "complete",
  fetchNextPage: vi.fn(),
  refetch: vi.fn(),
};

const PROPERTIES = [
  { id: "model", name: "Model", category: "system", type: "string" },
  { id: "latency", name: "Latency", category: "system", type: "number" },
];
const modelRow = (value) => ({
  field: "model",
  fieldName: "Model",
  fieldCategory: "system",
  fieldType: "string",
  operator: "in",
  value,
});

// Values come from this stand-in, one per click.
function PickValue({ value, onChange }) {
  const picked = Array.isArray(value) ? value : [];
  return (
    <button
      type="button"
      onClick={() => onChange([...picked, `v${picked.length + 1}`])}
    >
      Pick a value
    </button>
  );
}
PickValue.propTypes = { value: PropTypes.any, onChange: PropTypes.func };

const anchors = [];
function panel(props = {}) {
  const anchorEl = document.createElement("button");
  document.body.appendChild(anchorEl);
  anchors.push(anchorEl);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <TraceFilterPanel
        anchorEl={anchorEl}
        open
        onClose={vi.fn()}
        onApply={vi.fn()}
        currentFilters={[]}
        properties={PROPERTIES}
        projectId="project-1"
        showAi={false}
        showQueryTab={false}
        ValuePickerOverride={PickValue}
        {...props}
      />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  propertyCatalogMock.mockReturnValue(idle);
  filterValuesMock.mockReturnValue(idle);
  exactAttributeMock.mockReturnValue({ ...idle, data: [] });
  try {
    globalThis.localStorage?.clear();
  } catch {
    // No storage in this environment.
  }
});

afterEach(() => {
  while (anchors.length) anchors.pop().remove();
});

describe("Clear all", () => {
  it("waits for a whole filter in the hub panel", () => {
    panel({ designedPicker: true });
    expect(screen.queryByRole("button", { name: "Clear all" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    fireEvent.click(screen.getByText("Model"));
    expect(screen.queryByRole("button", { name: "Clear all" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Pick a value" }));
    expect(screen.getByRole("button", { name: "Clear all" })).toBeVisible();
  });

  it("stays visible in Observe's panel before a value is chosen", () => {
    panel();
    expect(screen.getByRole("button", { name: "Clear all" })).toBeVisible();
  });
});

describe("Clear all with a number that does not read", () => {
  it("waits until the number reads", () => {
    panel({
      designedPicker: true,
      currentFilters: [
        {
          field: "latency",
          fieldName: "Latency",
          fieldCategory: "system",
          fieldType: "number",
          operator: "greater_than",
          value: "abc",
        },
      ],
    });
    expect(screen.queryByRole("button", { name: "Clear all" })).toBeNull();
  });
});

describe("the Skills fields", () => {
  beforeEach(() => setSkillTracesOverride(true));
  afterEach(() => setSkillTracesOverride(null));

  it("count in All, as All lists them", () => {
    const quality = {
      name: "quality",
      property_id: "eval_metric:quality",
      category: "eval_metric",
      source: "traces",
      type: "string",
    };
    // One answer per read, the same between renders, as the hook's is.
    const read = (metrics) => ({
      ...idle,
      metrics,
      categoryCounts: {
        all: 1,
        system_metric: 0,
        eval_metric: 1,
        annotation_metric: 0,
        custom_attribute: 0,
        custom_column: 0,
      },
      categoryCountsExact: true,
      queryProvenance: "current_property_catalog",
    });
    const systemRead = read([]);
    const catalogRead = read([quality]);
    propertyCatalogMock.mockImplementation(({ category = "" }) =>
      category === "system_metric" ? systemRead : catalogRead,
    );
    panel({ properties: undefined, tab: "trace", source: "traces" });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    const count = (label) =>
      Number(screen.getByLabelText(`${label} property count`).textContent);
    const listed = ["System", "Evals", "Annotations", "Attributes", "Skills"];
    expect(count("Skills")).toBeGreaterThan(0);
    expect(count("All")).toBe(
      listed.reduce((sum, label) => sum + count(label), 0),
    );
  });
});

// The coding hub's All listed 37 of 41: its catalog's first page held only
// System fields, so its evals and attributes waited for a scroll.
describe("the designed All", () => {
  it("reads the catalog pages that hold the evals it counts", async () => {
    const system = Array.from({ length: 22 }, (_, i) => ({
      name: `field_${i}`,
      display_name: `Field ${i}`,
      category: "system_metric",
      source: "traces",
      type: "string",
      property_id: `system_attribute:traces:field_${i}`,
    }));
    const fetchNextPage = vi.fn();
    // One answer per read, the same between renders, as the hook's is.
    const read = (metrics, hasNextPage) => ({
      ...idle,
      metrics,
      categoryCounts: {
        all: 23,
        system_metric: 22,
        eval_metric: 1,
        annotation_metric: 0,
        custom_attribute: 0,
        custom_column: 0,
      },
      categoryCountsExact: true,
      queryProvenance: "current_property_catalog",
      hasNextPage,
      fetchNextPage,
    });
    const systemRead = read(system, false);
    const firstPage = read(system.slice(0, 20), true);
    propertyCatalogMock.mockImplementation(({ category = "" }) =>
      category === "system_metric" ? systemRead : firstPage,
    );
    panel({ properties: undefined, designedPicker: true });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    await waitFor(() => expect(fetchNextPage).toHaveBeenCalled());
  });
});

// Stands in for a value list that remembers it was opened.
function RemembersOpening({ propertyId }) {
  const [opened, setOpened] = React.useState(false);
  return (
    <button type="button" onClick={() => setOpened(true)}>
      {`${opened ? "opened" : "fresh"} ${propertyId}`}
    </button>
  );
}
RemembersOpening.propTypes = { propertyId: PropTypes.string };

describe("a new property on a row", () => {
  it("starts a fresh value list", () => {
    panel({
      ValuePickerOverride: RemembersOpening,
      properties: [
        ...PROPERTIES,
        { id: "tag", name: "Tag", category: "system", type: "string" },
      ],
      currentFilters: [modelRow([])],
    });
    fireEvent.click(screen.getByRole("button", { name: "fresh model" }));
    expect(screen.getByRole("button", { name: "opened model" })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Model" }));
    fireEvent.click(screen.getByText("Tag"));
    expect(screen.getByRole("button", { name: "fresh tag" })).toBeVisible();
  });
});

describe("the empty value", () => {
  it("opens the row's property picker", () => {
    panel();
    expect(screen.queryByPlaceholderText("Search properties...")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Select property first" }),
    );
    expect(screen.getByPlaceholderText("Search properties...")).toBeVisible();
  });

  // The row wraps: a button that may shrink under its words stays on the
  // first line of a phone's panel and prints over the operator beside it.
  it("never gets narrower than its words", () => {
    panel();
    const style = getComputedStyle(
      screen.getByRole("button", { name: "Select property first" }),
    );
    expect(style.flexShrink).toBe("0");
    expect(style.flexBasis).toBe("auto");
  });
});

describe("value-list operators", () => {
  it("read is or is one of by how many values the row holds", () => {
    panel({ valueListWords: true, currentFilters: [modelRow(["gpt-5.1"])] });
    expect(screen.getByText("is")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Pick a value" }));
    expect(screen.getByText("is one of")).toBeVisible();
  });

  it("keep the tracing words elsewhere", () => {
    panel({ currentFilters: [modelRow(["gpt-5.1", "gpt-4o"])] });
    expect(screen.getByText("equals")).toBeVisible();
  });
});

describe("Basic or Query", () => {
  it("opens on the mode last chosen for the same panels", () => {
    const first = panel({ showQueryTab: true, modeMemoryKey: "hub" });
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    first.unmount();
    panel({ showQueryTab: true, modeMemoryKey: "hub" });
    expect(screen.getByRole("tab", { name: "Query" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("reads Query tokens with Basic's words, side by side with no AND", () => {
    panel({
      showQueryTab: true,
      valueListWords: true,
      currentFilters: [
        modelRow(["gpt-5.1"]),
        {
          field: "latency",
          fieldName: "Latency",
          fieldCategory: "system",
          fieldType: "number",
          operator: "greater_than",
          value: "2000",
        },
      ],
    });
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    expect(screen.getByText(/^Model is gpt-5\.1$/)).toBeVisible();
    expect(screen.getByText(/^Latency greater than 2000$/)).toBeVisible();
    expect(screen.queryByText("AND")).toBeNull();
    expect(screen.queryByText(/equals/)).toBeNull();
  });

  it("lists the properties by Basic's names", async () => {
    panel({
      showQueryTab: true,
      designedPicker: true,
      properties: [
        { id: "name", name: "Trace Name", category: "system", type: "string" },
        {
          id: "trace_id",
          name: "Trace Id",
          category: "system",
          type: "string",
        },
        ...PROPERTIES,
      ],
    });
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    const input = screen.getByRole("combobox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "trace" } });
    const names = () =>
      screen.getAllByRole("option").map((option) => option.textContent);
    await waitFor(() =>
      expect(names().some((name) => name.includes("Trace ID"))).toBe(true),
    );
    expect(names().some((name) => name.includes("Trace Id"))).toBe(false);
  });

  it("opens on Basic where nothing is kept", () => {
    const first = panel({ showQueryTab: true, modeMemoryKey: "hub" });
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    first.unmount();
    panel({ showQueryTab: true });
    expect(screen.getByRole("tab", { name: "Basic" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });
});

describe("the value picker's keys", () => {
  it("move through the values with the arrows and pick with Enter", () => {
    panel({
      ValuePickerOverride: undefined,
      properties: [
        {
          id: "status",
          name: "Status",
          category: "system",
          type: "string",
          choices: ["OK", "ERROR", "UNSET"],
        },
      ],
      currentFilters: [
        {
          field: "status",
          fieldName: "Status",
          fieldCategory: "system",
          fieldType: "string",
          operator: "in",
          value: [],
        },
      ],
    });
    fireEvent.click(
      document.querySelector('[data-filter-value-trigger="status"]'),
    );
    const search = screen.getByPlaceholderText("Search values...");
    fireEvent.keyDown(search, { key: "ArrowDown" });
    fireEvent.keyDown(document.activeElement, { key: "ArrowDown" });
    const focused = document.activeElement;
    expect(focused).toHaveAttribute("data-filter-value-option", "ERROR");
    fireEvent.keyDown(focused, { key: "Enter" });
    expect(
      document.querySelector('[data-filter-value-option="ERROR"]'),
    ).toHaveAttribute("aria-checked", "true");
  });
});

describe("each value's sessions", () => {
  const modelChoices = (choices) => ({
    ValuePickerOverride: undefined,
    properties: [
      {
        id: "model",
        name: "Model",
        category: "system",
        type: "string",
        choices,
      },
    ],
    currentFilters: [modelRow([])],
  });
  const open = () =>
    fireEvent.click(
      document.querySelector('[data-filter-value-trigger="model"]'),
    );

  it("stand beside each value the read counted", () => {
    panel(
      modelChoices([
        { value: "gpt-5.1", label: "gpt-5.1", count: 1204 },
        { value: "o3", label: "o3", count: 0 },
      ]),
    );
    open();
    const row = document.querySelector('[data-filter-value-option="gpt-5.1"]');
    expect(row).toHaveTextContent("gpt-5.1");
    expect(row.querySelector("[data-filter-value-count]")).toHaveTextContent(
      "1,204",
    );
    expect(
      document
        .querySelector('[data-filter-value-option="o3"]')
        .querySelector("[data-filter-value-count]"),
    ).toHaveTextContent("0");
  });

  it("read as about that many where the read sampled", () => {
    panel(
      modelChoices([
        {
          value: "gpt-5.1",
          label: "gpt-5.1",
          count: 150000,
          countApprox: true,
        },
        { value: "o3", label: "o3", count: 40 },
      ]),
    );
    open();
    const approx = document
      .querySelector('[data-filter-value-option="gpt-5.1"]')
      .querySelector("[data-filter-value-count]");
    expect(approx).toHaveTextContent("~150,000");
    expect(approx).toHaveAttribute("title", "About 150,000");
    const exact = document
      .querySelector('[data-filter-value-option="o3"]')
      .querySelector("[data-filter-value-count]");
    expect(exact).toHaveTextContent(/^40$/);
    expect(exact).not.toHaveAttribute("title");
  });

  it("are left out where the read gives none", () => {
    panel(modelChoices(["gpt-5.1", { value: "o3", label: "o3" }]));
    open();
    expect(document.querySelector("[data-filter-value-count]")).toBeNull();
  });
});

// The hub's property picker as the design draws it (designedPicker);
// Observe's panels keep their own picker.
describe("the designed property picker", () => {
  const KINDS = [
    {
      id: "model",
      name: "Model",
      category: "system",
      type: "string",
      outputType: "string",
    },
    {
      id: "tone",
      name: "Tone",
      category: "eval",
      type: "string",
      outputType: "CHOICES",
    },
  ];
  const row = (name) =>
    screen.getByText(name).closest("[data-filter-property-option]");
  const exact = (all, system, evals, annotations, attributes) => ({
    ...idle,
    categoryCounts: {
      all,
      system_metric: system,
      eval_metric: evals,
      annotation_metric: annotations,
      custom_attribute: attributes,
      custom_column: 0,
    },
    categoryCountsExact: true,
  });
  const catalogPanel = (props) =>
    panel({ properties: undefined, source: "traces", tab: "trace", ...props });

  it("names a row's kind as the rail does, with an output chip on evals only", () => {
    panel({ properties: KINDS, designedPicker: true });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    expect(within(row("Model")).getByText("System")).toBeVisible();
    expect(within(row("Model")).queryByText("string")).toBeNull();
    expect(within(row("Tone")).getByText("Eval")).toBeVisible();
    expect(within(row("Tone")).getByText("CHOICE")).toBeVisible();
  });

  it("leaves Observe's chips as they are", () => {
    panel({ properties: KINDS });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    expect(within(row("Model")).getByText("system")).toBeVisible();
    expect(within(row("Model")).getByText("string")).toBeVisible();
    expect(within(row("Tone")).getByText("CHOICES")).toBeVisible();
  });

  it("shows no number for an empty category", () => {
    propertyCatalogMock.mockReturnValue(exact(39, 35, 3, 1, 0));
    catalogPanel({ designedPicker: true });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    expect(screen.getByLabelText("All property count")).toHaveTextContent("39");
    expect(screen.getByLabelText("Evals property count")).toHaveTextContent(
      "3",
    );
    expect(screen.queryByLabelText("Attributes property count")).toBeNull();
  });

  it("keeps each category's total while a search narrows the list", async () => {
    propertyCatalogMock.mockImplementation((args) =>
      args?.search ? exact(1, 1, 0, 0, 0) : exact(39, 35, 3, 1, 0),
    );
    catalogPanel({ designedPicker: true });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    fireEvent.change(screen.getByPlaceholderText("Search properties..."), {
      target: { value: "model" },
    });
    await waitFor(() =>
      expect(
        propertyCatalogMock.mock.calls.some(([a]) => a?.search === "model"),
      ).toBe(true),
    );
    expect(screen.getByLabelText("All property count")).toHaveTextContent("39");
    expect(screen.getByLabelText("System property count")).toHaveTextContent(
      "35",
    );
  });

  it("lists each system field once, the trace id first", () => {
    const own = (id, name) => ({
      id,
      name,
      category: "system",
      catalogSearchFallback: true,
    });
    const catalog = (id, name, category = "system") => ({
      id,
      name,
      category,
    });
    const listed = designedPickerProperties([
      own("name", "Trace Name"),
      catalog("trace_name", "Trace Name"),
      catalog("session", "Session"),
      catalog("tokens", "Tokens"),
      catalog("trace_id", "Trace Id"),
      catalog("cost", "Cost", "attribute"),
      own("session_id", "Session ID"),
      own("total_tokens", "Total Tokens"),
    ]);
    expect(listed.map((p) => [p.id, p.name])).toEqual([
      ["trace_id", "Trace ID"],
      ["name", "Trace Name"],
      ["cost", "Cost"],
      ["session_id", "Session ID"],
      ["total_tokens", "Total Tokens"],
    ]);
    // Two of the catalog's own: the full name stays, whichever comes first.
    const both = designedPickerProperties([
      catalog("session", "Session"),
      catalog("session_id", "Session ID"),
    ]);
    expect(both.map((p) => p.id)).toEqual(["session_id"]);
  });

  it("finds a property by its words, with _ - . read as spaces", () => {
    const traceId = { id: "trace_id", name: "Trace ID", category: "system" };
    const model = {
      id: "gen_ai.request.model",
      name: "gen_ai.request.model",
      category: "attribute",
    };
    expect(propertySearchMatches(traceId, "trace_id")).toBe(true);
    expect(propertySearchMatches(traceId, "Trace")).toBe(true);
    expect(propertySearchMatches(model, "request model")).toBe(true);
    expect(propertySearchMatches(model, "Request-Model")).toBe(true);
    expect(propertySearchMatches(model, "trace")).toBe(false);
    expect(propertySearchMatches(model, "")).toBe(true);
  });

  it("lists the Skills fields after System, Evals, Annotations and Attributes", () => {
    const listed = designedPickerProperties([
      { id: "model", name: "Model", category: "system" },
      { id: "skill.id", name: "Skill", category: "skills" },
      { id: "skill.version", name: "Version", category: "skills" },
      { id: "tone", name: "Tone", category: "eval" },
      { id: "helpful", name: "Helpful", category: "annotation" },
      { id: "plan", name: "plan", category: "attribute" },
    ]);
    expect(listed.map((p) => p.id)).toEqual([
      "model",
      "tone",
      "helpful",
      "plan",
      "skill.id",
      "skill.version",
    ]);
  });
});

describe("First Message's empty value", () => {
  it("asks to select values as other text fields do", () => {
    panel({
      source: "sessions",
      propertyNamespace: "sessions",
      ValuePickerOverride: undefined,
      properties: [
        {
          id: "first_message",
          name: "First Message",
          category: "system",
          type: "string",
          apiColType: "SYSTEM_METRIC",
        },
      ],
      currentFilters: [
        {
          field: "first_message",
          fieldName: "First Message",
          fieldCategory: "system",
          fieldType: "string",
          apiColType: "SYSTEM_METRIC",
          operator: "in",
          value: [],
        },
      ],
    });
    const trigger = document.querySelector(
      '[data-filter-value-trigger="first_message"]',
    );
    expect(trigger).toHaveTextContent("Select values...");
    expect(trigger).not.toHaveTextContent("Search or enter an exact value");
  });
});

describe("a field list that failed to read", () => {
  it("says so in the caller's words with Retry, not 'No properties found'", () => {
    const onCatalogRetry = vi.fn();
    panel({
      properties: [],
      designedPicker: true,
      catalogError: true,
      catalogErrorText: "Filter fields could not load. Try again.",
      onCatalogRetry,
    });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    expect(
      screen.getByText("Filter fields could not load. Try again."),
    ).toBeVisible();
    expect(screen.queryByText("No properties found")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onCatalogRetry).toHaveBeenCalledTimes(1);
  });

  // Fields kept from an earlier read: the panel lists them and says so.
  it("lists the properties it was given under the line about their read", () => {
    const onCatalogRetry = vi.fn();
    const line =
      "The latest values could not load. These were read on Dec 21, 7:00 PM.";
    panel({
      designedPicker: true,
      catalogError: true,
      catalogErrorText: line,
      onCatalogRetry,
    });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    expect(screen.getByText(line)).toBeVisible();
    PROPERTIES.forEach(({ name }) =>
      expect(screen.getAllByText(name)[0]).toBeVisible(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onCatalogRetry).toHaveBeenCalledTimes(1);
  });

  it("shows no Retry over listed properties while they are read again", () => {
    const line = "Reading the latest values…";
    panel({
      designedPicker: true,
      catalogError: true,
      catalogErrorText: line,
    });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    expect(screen.getByText(line)).toBeVisible();
    PROPERTIES.forEach(({ name }) =>
      expect(screen.getAllByText(name)[0]).toBeVisible(),
    );
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("draws Retry as a button, not a line of text", () => {
    panel({
      properties: [],
      designedPicker: true,
      catalogError: true,
      catalogErrorText: "Filter fields could not load. Try again.",
      onCatalogRetry: vi.fn(),
    });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    const retry = screen.getByRole("button", { name: "Retry" });
    expect(retry).toHaveClass("MuiButton-outlined");
    expect(retry.querySelector(".component-iconify")).not.toBeNull();
  });

  it("says it is loading while Retry reads again, not 'No properties found'", () => {
    panel({
      properties: [],
      designedPicker: true,
      catalogLoading: true,
      onCatalogRetry: vi.fn(),
    });
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    expect(screen.queryByText("No properties found")).toBeNull();
    const loading = screen.getAllByText("Loading properties…");
    expect(loading.length).toBeGreaterThan(0);
    loading.forEach((line) => expect(line).toBeVisible());
    // The read is running: no Retry to press twice.
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });
});

describe("a heading", () => {
  it("names the panel where its reach needs saying", () => {
    panel({ title: "Filter all projects" });
    expect(
      screen.getByRole("heading", { name: "Filter all projects" }),
    ).toBeVisible();
    expect(
      screen.getByRole("dialog", { name: "Filter all projects" }),
    ).toBeVisible();
  });

  it("is not there by default", () => {
    panel();
    expect(screen.queryByRole("heading")).toBeNull();
  });
});

describe("the match count", () => {
  const count = { matched: 1204, total: 184230, many: "sessions" };

  it("shows what the applied filters keep, of all", () => {
    panel({ matchCount: count, currentFilters: [modelRow(["gpt-5.1"])] });
    const line = screen.getByRole("status", {
      name: "1,204 of 184,230 sessions match",
    });
    expect(line).toHaveTextContent("1,204 / 184,230");
  });

  it("says it is counting while the page reads", () => {
    panel({
      matchCount: { pending: true },
      currentFilters: [modelRow(["gpt-5.1"])],
    });
    expect(screen.getByText("Counting…")).toBeVisible();
  });

  it("waits for a whole filter", () => {
    panel({ matchCount: count });
    expect(screen.queryByText("1,204")).toBeNull();
  });
});

// Typing the next Query field searches the catalog; the search's narrower
// list must not drop the field a made token names, or the token falls back
// to its raw id and the half-typed field is reset.
describe("the Query tab's fields while a search runs", () => {
  it("keeps a made token's field beside the search's own", () => {
    const known = buildQueryPropertyEntries(PROPERTIES).entries;
    const [latencyId] = known.find(([, p]) => p.id === "latency");
    // The search for "Model" lists only Model.
    const searched = known
      .filter(([, p]) => p.id === "model")
      .map(([value, p]) => ({ value, label: p.name, type: p.type }));
    const map = queryTokenFieldMap(known, searched);
    expect(map[latencyId]).toMatchObject({ label: "Latency", type: "number" });
    expect(Object.values(map).map((field) => field.label)).toEqual(
      expect.arrayContaining(["Model", "Latency"]),
    );
  });
});

// Ask AI sends only the fields the request's source can bind: one System
// field of another source made the server refuse the whole request.
describe("the Ask AI schema", () => {
  it("keeps a sessions panel to session fields, a trace panel to trace ones", () => {
    expect(aiSchemaAccepts("system_attribute:traces:model", "sessions")).toBe(
      false,
    );
    expect(
      aiSchemaAccepts("system_attribute:sessions:duration", "sessions"),
    ).toBe(true);
    expect(aiSchemaAccepts("system_attribute:users:user_id", "sessions")).toBe(
      true,
    );
    expect(aiSchemaAccepts("system_attribute:spans:model", "traces")).toBe(
      true,
    );
    expect(
      aiSchemaAccepts("system_attribute:sessions:duration", "traces"),
    ).toBe(false);
    // Evals, annotations and rows with no registry id are the server's call.
    expect(aiSchemaAccepts("eval_config:abc", "sessions")).toBe(true);
    expect(aiSchemaAccepts(undefined, "sessions")).toBe(true);
  });

  // The server binds no Skills row, and one refused row refused the coding
  // hub's whole request (422 ai_filter_grounding_too_broad).
  it("leaves the Skills rows out", () => {
    expect(
      aiSchemaAccepts("system_attribute:traces:skill.id", "traces", "skills"),
    ).toBe(false);
    expect(
      aiSchemaAccepts("system_attribute:traces:model", "traces", "system"),
    ).toBe(true);
  });
});
