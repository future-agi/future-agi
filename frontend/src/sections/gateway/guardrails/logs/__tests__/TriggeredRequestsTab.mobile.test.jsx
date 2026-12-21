import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { MockAgGrid, renderPage } from "../../__tests__/helpers";
import TriggeredRequestsTab from "../TriggeredRequestsTab";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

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

const log = (id, metadata, extra = {}) => ({
  id,
  request_id: `req_zz${id}`,
  model: "gpt-4o-mini",
  started_at: "2026-11-20T10:00:12Z",
  status_code: 200,
  metadata,
  ...extra,
});

describe("Guardrails logs words (g24d)", () => {
  beforeEach(() => {
    get.mockReset();
  });
  afterEach(() => {
    window.matchMedia = original;
  });

  it("says '1 request matched a rule' for one", async () => {
    get.mockResolvedValue({
      data: {
        count: 1,
        results: [log("a1", { guardrail_name: "pii-detection" })],
      },
    });
    renderPage(<TriggeredRequestsTab />);
    expect(
      await screen.findByText("1 request matched a rule"),
    ).toBeInTheDocument();
  });

  it("never leaves the rule empty and never prints the request id (grid)", async () => {
    get.mockResolvedValue({
      data: {
        count: 2,
        results: [
          log(
            "a1",
            {},
            {
              guardrail_results: {
                checks: [{ name: "pii-detection", action: "warn" }],
              },
            },
          ),
          log("a2", {}),
        ],
      },
    });
    renderPage(<TriggeredRequestsTab />);
    const first = await screen.findByTestId("row-a1");
    expect(within(first).getByText("PII detection")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("row-a2")).getByText("Rule not recorded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("req_zza1")).toBeNull();
  });

  it("card title is never empty and the request id is not printed (cards)", async () => {
    setNarrow(true);
    get.mockResolvedValue({
      data: { count: 1, results: [log("a2", {})] },
    });
    renderPage(<TriggeredRequestsTab />);
    const card = await screen.findByTestId("stacked-row-card");
    expect(within(card).getByText("Rule not recorded")).toBeInTheDocument();
    expect(screen.queryByText("req_zza2")).toBeNull();
  });
});
