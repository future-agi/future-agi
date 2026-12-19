import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import RequestTable from "../RequestTable";

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));

const baseRow = (id, overrides = {}) => ({
  id,
  request_id: `req-${id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  latency_ms: 12,
  input_tokens: 10,
  output_tokens: 5,
  total_tokens: 15,
  cost: "0.000000",
  cache_hit: false,
  metadata: null,
  started_at: "2026-12-13T10:00:00Z",
  ...overrides,
});

const mockState = vi.hoisted(() => ({
  data: { results: [], count: 0 },
  isLoading: false,
  error: null,
  refetch: () => {},
}));

vi.mock("../hooks/useRequestLogs", () => ({ default: () => mockState }));

const renderTable = (results) => {
  mockState.data = { results, count: results.length };
  return render(
    <RequestTable
      filters={{}}
      setFilter={vi.fn()}
      setFilters={vi.fn()}
      onSelectLog={vi.fn()}
      onClearFilters={vi.fn()}
    />,
  );
};

const gridRows = () =>
  within(screen.getByTestId("ag-grid")).getAllByRole("row").slice(1);

describe("RequestTable cache hit display", () => {
  beforeEach(() => {
    mockState.data = { results: [], count: 0 };
    mockState.isLoading = false;
    mockState.error = null;
  });

  it("renders Semantic badge with formatted similarity for metadata hit_semantic rows", () => {
    renderTable([
      baseRow("sem-meta", {
        cache_hit: true,
        metadata: {
          cache_status: "hit_semantic",
          cache_similarity: "0.9421",
        },
      }),
    ]);

    const badge = screen.getByTestId("semantic-cache-badge");
    expect(badge).toHaveTextContent("Semantic 0.94");
    expect(badge).toHaveAttribute("aria-label", "Semantic cache hit (0.94)");
    expect(screen.queryByLabelText("Served from cache")).toBeNull();
  });

  it("renders Semantic badge for metadata cache_status='semantic' and top-level cache fields", () => {
    renderTable([
      baseRow("sem-short", {
        cache_hit: true,
        metadata: {
          cache_status: "semantic",
          cache_similarity: 0.876,
        },
      }),
      baseRow("sem-top-level", {
        cache_hit: true,
        cache_status: "hit_semantic",
        cache_similarity: 0.915,
      }),
      baseRow("sem-no-sim", {
        cache_hit: true,
        metadata: {
          cache_status: "hit_semantic",
          cache_similarity: "not-a-number",
        },
      }),
    ]);

    const [shortRow, topLevelRow, noSimRow] = gridRows();
    expect(
      within(shortRow).getByTestId("semantic-cache-badge"),
    ).toHaveTextContent("Semantic 0.88");
    expect(
      within(topLevelRow).getByTestId("semantic-cache-badge"),
    ).toHaveTextContent("Semantic 0.92");
    expect(
      within(noSimRow).getByTestId("semantic-cache-badge"),
    ).toHaveTextContent(/^Semantic$/);
    expect(
      within(noSimRow).getByTestId("semantic-cache-badge"),
    ).toHaveAttribute("aria-label", "Semantic cache hit");
  });

  it("renders standard Served from cache badge for exact cache hits", () => {
    renderTable([
      baseRow("exact-status", {
        cache_hit: true,
        metadata: { cache_status: "hit_exact" },
      }),
      baseRow("exact-legacy", {
        cache_hit: true,
        metadata: null,
      }),
    ]);

    const [exactStatusRow, exactLegacyRow] = gridRows();
    expect(
      within(exactStatusRow).getByLabelText("Served from cache"),
    ).toBeInTheDocument();
    expect(
      within(exactStatusRow).queryByTestId("semantic-cache-badge"),
    ).toBeNull();
    expect(
      within(exactLegacyRow).getByLabelText("Served from cache"),
    ).toBeInTheDocument();
    expect(
      within(exactLegacyRow).queryByTestId("semantic-cache-badge"),
    ).toBeNull();
  });

  it("renders no cache badge for cache misses", () => {
    renderTable([
      baseRow("miss-meta", {
        cache_hit: false,
        metadata: { cache_status: "miss", cache_similarity: "0.42" },
      }),
      baseRow("miss-empty", {
        cache_hit: false,
        metadata: null,
      }),
    ]);

    expect(screen.queryByTestId("semantic-cache-badge")).toBeNull();
    expect(screen.queryByLabelText("Served from cache")).toBeNull();
  });
});
