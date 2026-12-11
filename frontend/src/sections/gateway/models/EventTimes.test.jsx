import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, waitFor } from "@testing-library/react";
import { onlineManager } from "@tanstack/react-query";

import { renderModelsAt } from "./test-fixtures/harness";
import ModelHealth from "./detail/ModelHealth";
import { catalogFreshness } from "./catalog";
import { localZoneName } from "../utils/timeZone";

// G2b: the Models page's event times are absolute <time>s with a full title;
// "Prices refreshed N ago" is a freshness indicator, so it stays relative and
// keeps the absolute fetch time in its title.
const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, ...api } };
});
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../components/__tests__/agGridMock");
  return { AgGridReact: MockAgGrid };
});

const ROUTES = [
  { key: "own:openai", label: "OpenAI", provider: "openai", sendAs: "gpt-4o" },
];
const NOW = new Date(2026, 10, 24, 6, 41, 9);
let client;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  api.get.mockReset();
  api.get.mockImplementation(async () => ({ data: { count: 5, results: [] } }));
});
afterEach(() => {
  cleanup();
  client?.clear();
  onlineManager.setOnline(true);
  vi.useRealTimers();
});

describe("Models event times (G2b)", () => {
  it("ModelHealth: Last checked is a ruled <time>, not a locale string", async () => {
    const view = renderModelsAt(
      "/dashboard/gateway/models/openai/gpt-4o",
      <ModelHealth routes={ROUTES} modelId="openai/gpt-4o" />,
    );
    client = view.client;
    const group = await screen.findByRole("group", {
      name: "OpenAI traffic status",
    });
    await waitFor(() => expect(group.querySelector("time")).toBeTruthy());
    const t = group.querySelector("time");
    expect(t).toHaveTextContent(/^06:41 AM$/);
    expect(t.getAttribute("title")).toMatch(/Nov 24, 2026, 06:41:09 AM/);
    expect(group).toHaveTextContent("Last checked");
    expect(group.textContent).not.toMatch(/\bago\b|just now/i);
  });

  it("catalogFreshness: freshness text stays relative, the tip carries the full absolute fetch time", () => {
    const fetched = new Date(2026, 10, 20, 10, 0, 12);
    const f = catalogFreshness([
      {
        provider: "openrouter",
        source: "live",
        fetched_at: fetched.toISOString(),
      },
      {
        provider: "acme",
        source: "price_card",
        fetched_at: fetched.toISOString(),
      },
    ]);
    expect(f.text).toMatch(/^Prices refreshed .*ago$/);
    const zone = localZoneName();
    expect(f.tip).toContain(
      `Catalog fetched Nov 20, 2026, 10:00:12 AM ${zone}.`,
    );
    expect(f.tip).toContain(
      `acme: the gateway's price card, read Nov 20, 10:00 AM ${zone}.`,
    );
    expect(f.tip).not.toMatch(/\bago\b|just now/i);
  });
});
