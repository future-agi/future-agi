import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RequestTable from "../RequestTable";

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));

const mockState = vi.hoisted(() => ({
  data: {
    results: [
      {
        id: "req-sem-1",
        request_id: "req-sem-1",
        model: "gpt-4o-mini",
        provider: "openai",
        status_code: 200,
        latency_ms: 12,
        input_tokens: 10,
        output_tokens: 5,
        total_tokens: 15,
        cost: "0.000000",
        cache_hit: true,
        cache_status: "hit_semantic",
        cache_similarity: 0.9421,
        metadata: { cache_status: "hit_semantic", cache_similarity: "0.9421" },
        started_at: "2026-12-13T10:00:00Z",
      },
    ],
    total: 1,
    count: 1,
  },
  isLoading: false,
  error: null,
  refetch: () => {},
}));

vi.mock("../hooks/useRequestLogs", () => ({ default: () => mockState }));

describe("RequestTable semantic cache hit display", () => {
  it("renders Semantic badge and similarity score for hit_semantic rows", () => {
    render(
      <RequestTable
        filters={{}}
        setFilter={vi.fn()}
        setFilters={vi.fn()}
        onSelectLog={vi.fn()}
        onClearFilters={vi.fn()}
      />,
    );
    expect(screen.getByTestId("semantic-cache-badge")).toHaveTextContent(
      "Semantic 0.94",
    );
  });
});
