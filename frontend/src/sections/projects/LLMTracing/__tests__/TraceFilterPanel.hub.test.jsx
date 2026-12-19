import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import TraceFilterPanel, {
  aiSchemaAccepts,
  buildQueryPropertyEntries,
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
  it("waits for a whole filter", () => {
    panel();
    expect(screen.queryByRole("button", { name: "Clear all" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    fireEvent.click(screen.getByText("Model"));
    expect(screen.queryByRole("button", { name: "Clear all" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Pick a value" }));
    expect(screen.getByRole("button", { name: "Clear all" })).toBeVisible();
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

  it("are left out where the read gives none", () => {
    panel(modelChoices(["gpt-5.1", { value: "o3", label: "o3" }]));
    open();
    expect(document.querySelector("[data-filter-value-count]")).toBeNull();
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
});
