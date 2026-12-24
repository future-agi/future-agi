import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { PropertyPicker } from "src/sections/projects/LLMTracing/PropertyPicker";
import {
  splitPickerProperties,
  topicAttributeProperties,
} from "../splitPicker";

// Split by and Which groups list, under Attributes, the attributes the
// topics' own units hold (E15's `attributes`), on a project whose property
// catalog lists none: the real picker, its catalog reads settled empty.

const propertyCatalogMock = vi.hoisted(() => vi.fn());
const legacyAttributeMetricsMock = vi.hoisted(() => vi.fn());
const exactAttributePropertiesMock = vi.hoisted(() => vi.fn());

vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  usePropertyCatalog: propertyCatalogMock,
  useLegacyDashboardMetricsPaginated: legacyAttributeMetricsMock,
}));
vi.mock(
  "src/sections/projects/LLMTracing/useExactTraceAttributeProperties",
  () => ({ useExactTraceAttributeProperties: exactAttributePropertiesMock }),
);

const emptyCatalog = {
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
const idle = {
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
const noExact = {
  data: [],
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
  totalCount: 0,
  exactSearchMatched: false,
  cursorRetryExhausted: false,
  continuationKey: null,
  debouncedSearch: "",
  refetch: vi.fn(),
};

const CATALOG = [
  { id: "model", name: "Model", category: "system", type: "string" },
];
const READ = {
  attributes: [
    { key: "language", value_type: "string", distinct: 4, units: 900 },
    { key: "country", value_type: "string", distinct: 5, units: 880 },
  ],
};

beforeEach(() => {
  propertyCatalogMock.mockReturnValue(emptyCatalog);
  legacyAttributeMetricsMock.mockReturnValue(idle);
  exactAttributePropertiesMock.mockReturnValue(noExact);
});

function renderPicker() {
  const anchorEl = document.createElement("button");
  document.body.appendChild(anchorEl);
  const { usable, eligible } = splitPickerProperties([
    ...CATALOG,
    ...topicAttributeProperties(READ, CATALOG),
  ]);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <PropertyPicker
        anchorEl={anchorEl}
        open
        onClose={vi.fn()}
        onSelect={vi.fn()}
        properties={usable}
        projectId="p1"
        source="spans"
        pickerSource="spans"
        unifiedCatalogActive
        propertyFilter={eligible}
        splitMode={{
          selectedId: null,
          suggestions: [],
          unavailable: [],
          formatName: (name) => name,
        }}
      />
    </QueryClientProvider>,
  );
}

const shown = () =>
  [...document.querySelectorAll("[data-filter-property-option]")].map((node) =>
    node.getAttribute("data-filter-property-option"),
  );

describe("the topics' own attributes in the picker", () => {
  it("lists them under Attributes though the catalog has none", () => {
    renderPicker();
    fireEvent.click(screen.getByRole("tab", { name: /^Attributes/ }));
    expect(shown()).toEqual(expect.arrayContaining(["language", "country"]));
    expect(screen.queryByText("No properties found")).toBeNull();
  });
});
