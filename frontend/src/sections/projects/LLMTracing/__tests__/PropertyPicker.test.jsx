import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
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
});
