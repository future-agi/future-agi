// The dataset filter speaks of columns, as the rest of the dataset page
// does, and its AI example names one of this dataset's own columns.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import TraceFilterPanel from "src/sections/projects/LLMTracing/TraceFilterPanel";
import {
  DATASET_FILTER_AI_PLACEHOLDER,
  datasetFilterAiPlaceholder,
} from "../DevelopFilterBox";

const settled = () => ({
  data: [],
  isLoading: false,
  isError: false,
  queryReadState: "complete",
  fetchNextPage: vi.fn(),
  hasNextPage: false,
  isFetchingNextPage: false,
  isFetchNextPageError: false,
  continuationKey: null,
  refetch: vi.fn(),
});

vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => ({ parseQuery: vi.fn(), loading: false, error: null }),
}));

vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useDashboardFilterValues: () => settled(),
  usePropertyCatalog: () => ({
    metrics: [],
    categoryCounts: { all: 0 },
    categoryCountsExact: true,
    legacyFallbackRequired: false,
    error: null,
    isLoading: false,
    isFetching: false,
    isRemoteCatalogSearchPending: false,
    fetchNextPage: vi.fn(),
    hasNextPage: false,
    isFetchingNextPage: false,
    isFetchNextPageError: false,
    queryReadState: "complete",
    refetch: vi.fn(),
  }),
}));

vi.mock(
  "src/sections/projects/LLMTracing/useExactTraceAttributeProperties",
  () => ({
    useExactTraceAttributeProperties: () => ({
      ...settled(),
      fetchNextExactPage: vi.fn(),
      hasNextExactPage: false,
      isFetching: false,
      isFetchingExactSearch: false,
      isFetchingNextExactPage: false,
      browseStatus: "exhausted",
      totalCount: 0,
      pageCount: 1,
      exactSearchMatched: false,
      cursorRetryExhausted: false,
      debouncedSearch: "",
    }),
  }),
);

afterEach(cleanup);

const COLUMNS = [
  { id: "c-q", name: "question", type: "string", category: "dataset" },
  {
    id: "c-a",
    name: "expected_answer",
    type: "string",
    category: "dataset",
  },
];

const renderPanel = (source) => {
  const anchorEl = document.createElement("button");
  document.body.appendChild(anchorEl);
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceFilterPanel
        anchorEl={anchorEl}
        open
        onClose={vi.fn()}
        onApply={vi.fn()}
        currentFilters={[]}
        properties={COLUMNS}
        projectId="d1"
        source={source}
        showAi={false}
        showQueryTab={false}
      />
    </QueryClientProvider>,
  );
};

describe("dataset filter words", () => {
  it("calls the field a column, not a property", () => {
    renderPanel("dataset");
    expect(
      screen.getByRole("button", { name: "Column", exact: true }),
    ).toBeInTheDocument();
    expect(screen.getByText("Select a column first")).toBeInTheDocument();
    expect(screen.queryByText("Property")).not.toBeInTheDocument();
    expect(screen.queryByText(/select property/i)).not.toBeInTheDocument();
  });

  it("builds the AI example from this dataset's own columns", () => {
    const example = datasetFilterAiPlaceholder(COLUMNS);
    expect(example).toBe("e.g. question is empty");
    expect(example).not.toMatch(/tier|enterprise/);
    expect(example.length).toBeLessThanOrEqual(36);
  });

  it("skips columns of other kinds and names that do not fit a phone", () => {
    expect(
      datasetFilterAiPlaceholder([
        { id: "e", name: "accuracy", category: "evaluation" },
        { id: "l", name: "a".repeat(40), category: "dataset" },
        { id: "n", name: "notes", category: "dataset" },
      ]),
    ).toBe("e.g. notes is empty");
  });

  it("falls back to a sentence that names no column the dataset lacks", () => {
    expect(datasetFilterAiPlaceholder([])).toBe(DATASET_FILTER_AI_PLACEHOLDER);
    expect(DATASET_FILTER_AI_PLACEHOLDER).not.toMatch(/tier|enterprise/);
  });
});
