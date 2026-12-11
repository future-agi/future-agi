import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, waitFor, within } from "@testing-library/react";

import { renderModelsAt } from "../test-fixtures/harness";
import { OrgServedOverview } from "./ModelOverview";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, ...api } };
});
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../../components/__tests__/agGridMock");
  return { AgGridReact: MockAgGrid };
});

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

const ROW = {
  id: "openai/gpt-4o",
  access: "own_key",
  model: {},
  ownRoutes: [
    { providerId: "openai", providerName: "OpenAI", sendAs: "gpt-4o" },
  ],
};

beforeEach(() => {
  api.get.mockReset();
  api.get.mockImplementation(async (_url, { params }) => ({
    data: {
      count: params.is_error ? 1 : 5,
      results: params.ordering
        ? [{ latency_ms: params.page === 3 ? 120 : 400 }]
        : [],
    },
  }));
});
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

const open = () =>
  renderModelsAt(
    "/dashboard/gateway/models/openai/gpt-4o",
    <OrgServedOverview row={ROW} />,
  );

describe("Model detail below 640px", () => {
  it("lists Routes as stacked cards, not a sideways-scrolling table", () => {
    setNarrow(true);
    open();
    const routes = screen.getByRole("region", { name: "Routes" });
    expect(within(routes).queryByTestId("ag-grid")).toBeNull();
    const cards = within(routes).getAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(1);
    expect(cards[0]).toHaveTextContent("OpenAI");
    expect(cards[0]).toHaveTextContent("gpt-4o");
    expect(cards[0]).toHaveTextContent("billed by your provider");
  });

  it("lists Live health as stacked cards with requests, errors, p50, p95 and logs", async () => {
    setNarrow(true);
    open();
    const health = screen.getByRole("region", { name: "Live health" });
    const card = await waitFor(() => {
      const [first] = within(health).getAllByTestId("stacked-row-card");
      expect(first).toHaveTextContent("5 requests");
      return first;
    });
    expect(within(health).queryByTestId("ag-grid")).toBeNull();
    expect(card).toHaveTextContent("OpenAI");
    expect(card).toHaveTextContent("20% errors");
    expect(card).toHaveTextContent("p50 120 ms");
    expect(card).toHaveTextContent("p95 400 ms");
    expect(
      within(card).getByRole("link", { name: "Open logs" }),
    ).toBeInTheDocument();
  });

  it("keeps the tables from 640px up", async () => {
    setNarrow(false);
    open();
    const routes = screen.getByRole("region", { name: "Routes" });
    expect(within(routes).getByTestId("ag-grid")).toBeInTheDocument();
    const health = screen.getByRole("region", { name: "Live health" });
    expect(await within(health).findByTestId("ag-grid")).toBeInTheDocument();
  });
});
