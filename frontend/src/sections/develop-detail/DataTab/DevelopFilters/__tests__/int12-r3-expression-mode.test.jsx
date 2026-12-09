// The Filter panel is the one way in to filtering: Basic, Query and
// Expression are its modes, and it opens on Expression while one is set.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import TraceFilterPanel from "src/sections/projects/LLMTracing/TraceFilterPanel";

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

const renderPanel = (extra = {}) => {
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
        source="dataset"
        showAi={false}
        showQueryTab
        {...extra}
      />
    </QueryClientProvider>,
  );
};

const EXPRESSION_BODY = (
  <div data-testid="expression-body">len(question) &gt; 3</div>
);

describe("filter panel expression mode", () => {
  it("offers Basic, Query and Expression as the panel's three modes", () => {
    renderPanel({ expressionTab: EXPRESSION_BODY });
    const tabs = screen.getAllByRole("tab").map((t) => t.textContent);
    expect(tabs).toEqual(["Basic", "Query", "Expression"]);
    expect(screen.queryByTestId("expression-body")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Expression" }));
    expect(screen.getByTestId("expression-body")).toBeInTheDocument();
  });

  it("opens on the Expression mode while an expression is set", () => {
    renderPanel({ expressionTab: EXPRESSION_BODY, initialTab: "expression" });
    expect(screen.getByRole("tab", { name: "Expression" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByTestId("expression-body")).toHaveTextContent(
      "len(question) > 3",
    );
  });

  it("shows only Basic and Query where no expression mode is passed", () => {
    renderPanel();
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual([
      "Basic",
      "Query",
    ]);
  });
});
