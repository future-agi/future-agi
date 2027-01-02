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

const log = (id, extra = {}) => ({
  id,
  request_id: `req_${id}`,
  model: "gpt-4o-mini",
  started_at: "2026-11-20T10:00:12Z",
  status_code: 200,
  metadata: {},
  ...extra,
});

// The header and the rows tell one story: a request the list holds as
// matched names its rule, or says the rule was not recorded; a request the
// log itself marks as not matched is not counted or listed.
describe("Guardrails logs: header agrees with rows", () => {
  beforeEach(() => {
    get.mockReset();
  });
  afterEach(() => {
    window.matchMedia = original;
  });

  it("leaves out requests the log marks as not matched, and counts only the rest", async () => {
    get.mockResolvedValue({
      data: {
        count: 3,
        results: [
          log("m1", {
            guardrail_triggered: true,
            metadata: { guardrail_name: "pii-detection" },
          }),
          log("n1", { guardrail_triggered: false }),
          log("n2", { guardrail_triggered: false }),
        ],
      },
    });
    renderPage(<TriggeredRequestsTab />);
    expect(
      await screen.findByText("1 request matched a rule"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("row-m1")).toBeInTheDocument();
    expect(screen.queryByTestId("row-n1")).toBeNull();
    expect(screen.queryByText("No rule")).toBeNull();
  });

  it("shows the empty state when no listed request matched", async () => {
    get.mockResolvedValue({
      data: {
        count: 2,
        results: [
          log("n1", { guardrail_triggered: false }),
          log("n2", { guardrail_triggered: false }),
        ],
      },
    });
    renderPage(<TriggeredRequestsTab />);
    expect(
      await screen.findByText("No request has matched a rule yet"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/2 requests matched a rule/)).toBeNull();
  });

  it("says the rule was not recorded on a matched request, not 'No rule' (cards)", async () => {
    setNarrow(true);
    get.mockResolvedValue({
      data: { count: 1, results: [log("m2", { guardrail_triggered: true })] },
    });
    renderPage(<TriggeredRequestsTab />);
    const card = await screen.findByTestId("stacked-row-card");
    expect(within(card).getByText("Rule not recorded")).toBeInTheDocument();
    expect(screen.queryByText("No rule")).toBeNull();
    expect(screen.getByText("1 request matched a rule")).toBeInTheDocument();
  });
});
