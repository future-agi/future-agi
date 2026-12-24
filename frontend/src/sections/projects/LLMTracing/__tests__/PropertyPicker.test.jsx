import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as PropertyPickerModule from "../PropertyPicker";
import * as TraceFilterPanelModule from "../TraceFilterPanel";

const { PropertyPicker } = PropertyPickerModule;

const propertyCatalogMock = vi.hoisted(() => vi.fn());
const legacyAttributeMetricsMock = vi.hoisted(() => vi.fn());
const exactAttributePropertiesMock = vi.hoisted(() => vi.fn());

vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  usePropertyCatalog: propertyCatalogMock,
  useLegacyDashboardMetricsPaginated: legacyAttributeMetricsMock,
}));

vi.mock("../useExactTraceAttributeProperties", () => ({
  useExactTraceAttributeProperties: exactAttributePropertiesMock,
}));

const PROPERTIES = [
  { id: "latency", name: "Latency", category: "system", type: "number" },
  { id: "toxicity", name: "Toxicity", category: "eval", type: "number" },
  {
    id: "thumbs",
    name: "Thumbs rating",
    category: "annotation",
    type: "string",
  },
];

const PLAN_ATTRIBUTE = {
  id: "customer.plan",
  name: "customer.plan",
  category: "attribute",
  rawCategory: "custom_attribute",
  type: "string",
  apiColType: "SPAN_ATTRIBUTE",
};

const settledCatalog = {
  metrics: [],
  categoryCounts: null,
  categoryCountsExact: false,
  legacyFallbackRequired: false,
  error: null,
  isLoading: false,
  isFetching: false,
  isRemoteCatalogSearchPending: false,
  isRemoteCatalogNextPagePending: false,
  isError: false,
  isSuccess: true,
  hasNextPage: false,
  isFetchingNextPage: false,
  isFetchNextPageError: false,
  cursorChainStopped: false,
  continuationKey: null,
  fetchNextPage: vi.fn(),
  data: { pages: [] },
};

// The legacy attribute reader stays idle so the retained attribute hook
// below owns the attribute inventory in every case.
const idleLegacyAttributeMetrics = {
  metrics: [],
  total: 0,
  isLoading: false,
  isSuccess: false,
  isError: false,
  hasNextPage: false,
  isFetchingNextPage: false,
  isFetchNextPageError: false,
  continuationKey: null,
  fetchNextPage: vi.fn(),
  refetch: vi.fn(),
};

const exactAttributeState = (overrides = {}) => ({
  data: [PLAN_ATTRIBUTE],
  isFetching: false,
  fetchNextPage: vi.fn(),
  hasNextPage: false,
  isFetchingNextPage: false,
  fetchNextExactPage: vi.fn(),
  hasNextExactPage: false,
  isFetchingExactSearch: false,
  isFetchingNextExactPage: false,
  isFetchNextPageError: false,
  exactSearchError: null,
  queryReadState: "complete",
  browseStatus: "exhausted",
  totalCount: 1,
  exactSearchMatched: false,
  cursorRetryExhausted: false,
  continuationKey: null,
  debouncedSearch: "",
  refetch: vi.fn(),
  ...overrides,
});

const anchors = [];

beforeEach(() => {
  propertyCatalogMock.mockReturnValue(settledCatalog);
  legacyAttributeMetricsMock.mockReturnValue(idleLegacyAttributeMetrics);
  exactAttributePropertiesMock.mockReturnValue(exactAttributeState());
});

afterEach(() => {
  while (anchors.length) anchors.pop().remove();
});

function renderPicker(props = {}) {
  const anchorEl = document.createElement("button");
  document.body.appendChild(anchorEl);
  anchors.push(anchorEl);
  const onSelect = vi.fn();
  const onClose = vi.fn();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <PropertyPicker
        anchorEl={anchorEl}
        open
        onClose={onClose}
        onSelect={onSelect}
        properties={PROPERTIES}
        projectId="project-fixture"
        source="traces"
        {...props}
      />
    </QueryClientProvider>,
  );
  return { onSelect, onClose };
}

const typeSearch = (value) =>
  fireEvent.change(screen.getByPlaceholderText("Search properties..."), {
    target: { value },
  });

const visibleOptionIds = () =>
  [
    ...document.querySelectorAll(
      "[data-filter-property-option]:not([data-filter-property-manual-exact])",
    ),
  ].map((node) => node.getAttribute("data-filter-property-option"));

describe("PropertyPicker module", () => {
  it("re-exports the picker and its helpers unchanged", () => {
    for (const name of [
      "PropertyPicker",
      "PropertyPickerPaginationControl",
      "mergeRetainedAttributeProperties",
      "shouldUseLegacyAttributeSearchFallback",
      "shouldUseRetainedAttributePages",
    ]) {
      expect(typeof PropertyPickerModule[name]).toBe("function");
      expect(PropertyPickerModule[name]).toBe(TraceFilterPanelModule[name]);
    }
  });
});

describe("PropertyPicker", () => {
  it("narrows the list to properties matching the search", () => {
    const { onSelect, onClose } = renderPicker();

    expect(visibleOptionIds()).toEqual([
      "latency",
      "toxicity",
      "thumbs",
      "customer.plan",
    ]);

    typeSearch("plan");
    expect(visibleOptionIds()).toEqual(["customer.plan"]);

    typeSearch("Thumbs");
    expect(visibleOptionIds()).toEqual(["thumbs"]);

    typeSearch("no-such-property");
    expect(visibleOptionIds()).toEqual([]);

    typeSearch("plan");
    fireEvent.click(
      document.querySelector('[data-filter-property-option="customer.plan"]'),
    );
    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({ id: "customer.plan", category: "attribute" }),
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("counts each rail bucket and filters the list by the chosen bucket", () => {
    renderPicker();

    expect(screen.getByLabelText("All property count")).toHaveTextContent("4");
    expect(screen.getByLabelText("System property count")).toHaveTextContent(
      "1",
    );
    expect(screen.getByLabelText("Evals property count")).toHaveTextContent(
      "1",
    );
    expect(
      screen.getByLabelText("Annotations property count"),
    ).toHaveTextContent("1");
    expect(
      screen.getByLabelText("Attributes property count"),
    ).toHaveTextContent("1");

    fireEvent.click(screen.getByText("Evals"));
    expect(visibleOptionIds()).toEqual(["toxicity"]);

    fireEvent.click(screen.getByText("Attributes"));
    expect(visibleOptionIds()).toEqual(["customer.plan"]);

    fireEvent.click(screen.getByText("System"));
    expect(visibleOptionIds()).toEqual(["latency"]);

    // The chosen bucket still applies while searching.
    typeSearch("plan");
    expect(visibleOptionIds()).toEqual([]);

    fireEvent.click(screen.getByText("All"));
    expect(visibleOptionIds()).toEqual(["customer.plan"]);
  });

  it("offers 'Use exact attribute:' for an unseen key once lookup is done", () => {
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({
        data: [],
        totalCount: 0,
        debouncedSearch: "order.region",
      }),
    );
    const { onSelect, onClose } = renderPicker();

    typeSearch("order.region");

    const manualOption = document.querySelector(
      "[data-filter-property-manual-exact]",
    );
    expect(manualOption).toHaveTextContent("Use exact attribute: order.region");
    expect(manualOption).toHaveAttribute(
      "data-filter-property-option",
      "order.region",
    );

    fireEvent.click(manualOption);
    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({
        id: "order.region",
        category: "attribute",
        type: "string",
        apiColType: "SPAN_ATTRIBUTE",
        isManualExactAttribute: true,
      }),
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("does not offer 'Use exact attribute:' for a key that is already listed", () => {
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({ debouncedSearch: "customer.plan" }),
    );
    renderPicker();

    typeSearch("customer.plan");

    expect(visibleOptionIds()).toEqual(["customer.plan"]);
    expect(
      document.querySelector("[data-filter-property-manual-exact]"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/Use exact attribute:/)).not.toBeInTheDocument();
  });

  it("does not offer 'Use exact attribute:' while more attribute pages remain", () => {
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({
        data: [],
        totalCount: null,
        hasNextPage: true,
        browseStatus: "exhausted",
        debouncedSearch: "order.region",
      }),
    );
    renderPicker();

    typeSearch("order.region");

    expect(
      document.querySelector("[data-filter-property-manual-exact]"),
    ).not.toBeInTheDocument();
  });

  it("does not offer 'Use exact attribute:' before attribute discovery ends", () => {
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({
        data: [],
        totalCount: null,
        hasNextPage: false,
        browseStatus: "continuation",
        debouncedSearch: "order.region",
      }),
    );
    renderPicker();

    typeSearch("order.region");

    expect(
      document.querySelector("[data-filter-property-manual-exact]"),
    ).not.toBeInTheDocument();
  });

  it("shows 'No properties found' when nothing in the bucket matches", () => {
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({ debouncedSearch: "no-such-property" }),
    );
    renderPicker();

    fireEvent.click(screen.getByText("Evals"));
    typeSearch("no-such-property");

    expect(visibleOptionIds()).toEqual([]);
    expect(
      document.querySelector("[data-filter-property-manual-exact]"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("No properties found")).toBeInTheDocument();
  });

  it("offers 'Use exact attribute:' under the catalog once its search settles", async () => {
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({ data: [], browseStatus: undefined }),
    );
    renderPicker({ unifiedCatalogActive: true });

    typeSearch("order.region");

    await waitFor(() =>
      expect(
        document.querySelector("[data-filter-property-manual-exact]"),
      ).toHaveTextContent("Use exact attribute: order.region"),
    );
  });

  it("does not append 'Use exact attribute:' under the catalog when properties match the search", async () => {
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({ data: [], browseStatus: undefined }),
    );
    renderPicker({
      unifiedCatalogActive: true,
      properties: [
        {
          id: "eval-1",
          name: "prefix-eval-a",
          category: "eval",
          type: "string",
        },
        {
          id: "eval-2",
          name: "prefix-eval-b",
          category: "eval",
          type: "string",
        },
      ],
    });

    typeSearch("prefix-eval");

    await waitFor(() => {
      const ids = [
        ...document.querySelectorAll("[data-filter-property-option]"),
      ].map((node) => node.getAttribute("data-filter-property-option"));
      expect(ids).toEqual(["eval-1", "eval-2"]);
    });
    expect(
      document.querySelector("[data-filter-property-manual-exact]"),
    ).not.toBeInTheDocument();
  });

  it("does not append 'Use exact attribute:' when attribute discovery is exhausted but properties match the search", async () => {
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({
        data: [],
        browseStatus: "exhausted",
        hasNextPage: false,
        debouncedSearch: "prefix-eval",
      }),
    );
    legacyAttributeMetricsMock.mockReturnValue({
      ...idleLegacyAttributeMetrics,
      isSuccess: true,
    });
    renderPicker({
      unifiedCatalogActive: true,
      pickerSource: "spans",
      source: "spans",
      properties: [
        {
          id: "eval-1",
          name: "prefix-eval-a",
          category: "eval",
          type: "string",
        },
        {
          id: "eval-2",
          name: "prefix-eval-b",
          category: "eval",
          type: "string",
        },
      ],
    });

    typeSearch("prefix-eval");

    await waitFor(() => {
      const ids = [
        ...document.querySelectorAll("[data-filter-property-option]"),
      ].map((node) => node.getAttribute("data-filter-property-option"));
      expect(ids).toEqual(["eval-1", "eval-2"]);
    });
    expect(
      document.querySelector("[data-filter-property-manual-exact]"),
    ).not.toBeInTheDocument();
  });
});

describe("an unseen key on a traces picker under the catalog", () => {
  it("offers 'Use exact attribute:' once the legacy read finds nothing", async () => {
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({ data: [], debouncedSearch: "order.region" }),
    );
    legacyAttributeMetricsMock.mockReturnValue({
      ...idleLegacyAttributeMetrics,
      isSuccess: true,
    });
    renderPicker({ unifiedCatalogActive: true, pickerSource: "traces" });

    typeSearch("order.region");

    await waitFor(() =>
      expect(
        document.querySelector("[data-filter-property-manual-exact]"),
      ).toHaveTextContent("Use exact attribute: order.region"),
    );
  });
});

describe("PropertyPicker keys", () => {
  const search = () => screen.getByPlaceholderText("Search properties...");
  const highlighted = () => {
    const row = document.querySelector('[data-highlighted="true"]');
    return row?.getAttribute("data-filter-property-option");
  };

  it("moves with the arrow keys and picks with Enter", () => {
    const { onSelect, onClose } = renderPicker();
    expect(highlighted()).toBeUndefined();
    fireEvent.keyDown(search(), { key: "ArrowDown" });
    fireEvent.keyDown(search(), { key: "ArrowDown" });
    expect(highlighted()).toBe("toxicity");
    fireEvent.keyDown(search(), { key: "ArrowUp" });
    expect(highlighted()).toBe("latency");
    fireEvent.keyDown(search(), { key: "Enter" });
    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({ id: "latency" }),
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("points at the first match while typing", () => {
    const { onSelect } = renderPicker();
    typeSearch("plan");
    expect(highlighted()).toBe("customer.plan");
    fireEvent.keyDown(search(), { key: "Enter" });
    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({ id: "customer.plan" }),
    );
  });

  it("closes on Esc, and the Esc goes no further", () => {
    const { onClose } = renderPicker();
    const handled = !fireEvent.keyDown(search(), { key: "Escape" });
    expect(onClose).toHaveBeenCalled();
    expect(handled).toBe(true);
  });

  it("closes on Esc from the category rail too, and the Esc goes no further", () => {
    const { onClose } = renderPicker();
    const all = screen.getByRole("button", { name: /^All/ });
    const handled = !fireEvent.keyDown(all, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(handled).toBe(true);
  });

  it("reaches the category rail with Tab and picks a category with Enter", async () => {
    const user = userEvent.setup();
    renderPicker();
    expect(search()).toHaveFocus();
    await user.tab();
    const all = screen.getByRole("button", { name: /^All/ });
    expect(all).toHaveFocus();
    expect(all).toHaveAttribute("aria-pressed", "true");
    await user.tab();
    const system = screen.getByRole("button", { name: /^System/ });
    expect(system).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(system).toHaveAttribute("aria-pressed", "true");
    expect(visibleOptionIds()).toEqual(["latency"]);
  });
});

describe("PropertyPicker for Split by", () => {
  const TRACE_ID = {
    id: "trace_id",
    name: "Trace ID",
    category: "system",
    type: "string",
  };
  const splitMode = (overrides = {}) => ({
    selectedId: null,
    onNone: vi.fn(),
    suggestions: [
      {
        id: "customer.plan",
        label: "Plan",
        chip: "↓36",
        chipLabel: "Biggest gap ↓36",
        top: true,
        tip: "Explains most · Plan = pro is 36 points lower on Refunds",
        onSelect: vi.fn(),
      },
    ],
    suggestionsTip: "Biggest resolution gap when split by this",
    unavailable: [
      { property: TRACE_ID, reason: "Per-session ID: can’t be split" },
    ],
    formatName: (name) => name,
    ...overrides,
  });

  it("pins None and leads with the suggested splits", () => {
    const mode = splitMode();
    const { onClose } = renderPicker({ splitMode: mode });
    const none = document.querySelector('[data-split-option="none"]');
    expect(none).toHaveAttribute("aria-selected", "true");
    const suggested = document.querySelector(
      '[data-split-option="customer.plan"]',
    );
    expect(suggested).toHaveTextContent("Plan↓36");
    expect(suggested).toHaveAttribute("title", mode.suggestions[0].tip);
    expect(screen.getByText("Suggested")).toBeVisible();
    // A suggested property is not listed a second time.
    expect(visibleOptionIds()).toEqual(["latency", "toxicity", "thumbs"]);
    fireEvent.click(suggested);
    expect(mode.suggestions[0].onSelect).toHaveBeenCalled();
    expect(onClose).toHaveBeenCalled();
  });

  it("groups All by category, without chips or rail totals", () => {
    renderPicker({ splitMode: splitMode() });
    // The rail's System and the list's System header.
    expect(screen.getAllByText("System")).toHaveLength(2);
    expect(screen.queryByLabelText("All property count")).toBeNull();
    // Its rail is a list of tabs, named without the totals.
    expect(screen.getByRole("tab", { name: "All" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.queryByLabelText("Property search result count")).toBeNull();
    const row = document.querySelector(
      '[data-filter-property-option="latency"]',
    );
    expect(row).toHaveAttribute("role", "option");
    expect(row.querySelector(".MuiChip-root")).toBeNull();
    typeSearch("lat");
    expect(screen.getByLabelText("Property search result count")).toBeVisible();
  });

  it("marks the current split", () => {
    renderPicker({ splitMode: splitMode({ selectedId: "latency" }) });
    expect(
      document.querySelector('[data-filter-property-option="latency"]'),
    ).toHaveAttribute("aria-selected", "true");
    expect(
      document.querySelector('[data-split-option="none"]'),
    ).toHaveAttribute("aria-selected", "false");
  });

  it("lists what can't split behind Show N more, with the reason", () => {
    renderPicker({ splitMode: splitMode() });
    expect(screen.queryByText("Trace ID")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show 1 more" }));
    expect(screen.getByText("Can’t split")).toBeVisible();
    const row = screen.getByText("Trace ID").closest('[role="option"]');
    expect(row).toHaveAttribute("aria-disabled", "true");
    expect(row).toHaveAttribute("title", "Per-session ID: can’t be split");
    fireEvent.click(row);
    fireEvent.click(screen.getByRole("button", { name: "Show less" }));
    expect(screen.queryByText("Trace ID")).toBeNull();
  });

  // Voice: the span key catalog holds none of the attributes the calls'
  // topic units carry (clinic, language). Split by lists them as its own
  // rows; a search found only "Use exact attribute" once the attribute
  // read settled empty.
  it("finds the topics' own attributes by search once the attribute read settles empty", async () => {
    legacyAttributeMetricsMock.mockReturnValue({
      ...idleLegacyAttributeMetrics,
      isSuccess: true,
    });
    exactAttributePropertiesMock.mockReturnValue(
      exactAttributeState({ data: [], totalCount: 0 }),
    );
    const clinic = {
      id: "clinic",
      registryId: "custom_attribute:clinic",
      name: "clinic",
      category: "attribute",
      rawCategory: "custom_attribute",
      type: "string",
      apiColType: "SPAN_ATTRIBUTE",
      catalogSearchFallback: true,
    };
    renderPicker({
      splitMode: splitMode(),
      properties: [...PROPERTIES, clinic],
      source: "spans",
      pickerSource: "spans",
      unifiedCatalogActive: true,
    });
    typeSearch("clinic");
    await waitFor(() => expect(visibleOptionIds()).toEqual(["clinic"]), {
      timeout: 3000,
    });
  });

  it("counts what can't split only once the catalog is read whole", () => {
    renderPicker({ splitMode: splitMode(), hasNextCatalogPage: true });
    expect(screen.getByRole("button", { name: "Show more" })).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /^Show \d+ more$/ }),
    ).toBeNull();
  });

  it("lists each System field once when the catalog names it twice", () => {
    const system = (name, source) => ({
      name,
      display_name: "Model",
      type: "string",
      category: "system_metric",
      source,
      property_id: `system_attribute:${source}:${name}`,
    });
    propertyCatalogMock.mockReturnValue({
      ...settledCatalog,
      metrics: [system("model", "traces"), system("llm_model", "spans")],
      queryProvenance: "current_property_catalog",
    });
    renderPicker({
      splitMode: splitMode(),
      properties: [
        { id: "model", name: "Model", category: "system", type: "string" },
      ],
      unifiedCatalogActive: true,
      catalogQueryProvenance: "current_property_catalog",
    });
    expect(screen.getAllByText("Model")).toHaveLength(1);
  });

  it("picks None from the keys too", () => {
    const mode = splitMode();
    renderPicker({ splitMode: mode });
    const input = screen.getByPlaceholderText("Search properties...");
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mode.onNone).toHaveBeenCalled();
  });
});
