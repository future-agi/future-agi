// Guardrails triggered requests below 640px: stacked cards instead of the grid.
import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { MockAgGrid, renderPage } from "../../__tests__/helpers";
import TriggeredRequestsTab from "../TriggeredRequestsTab";

const { get, navigate } = vi.hoisted(() => ({
  get: vi.fn(),
  navigate: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => navigate,
}));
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

const mk = (id, action, reason) => ({
  id,
  request_id: `req-${id}`,
  model: "gpt-4o-mini",
  started_at: "2026-11-20T10:00:12Z",
  status_code: 403,
  error_message: reason,
  guardrail_triggered: true,
  metadata: { guardrail_name: "keyword-blocklist", guardrail_action: action },
});

describe("Guardrails triggered requests, stacked cards below 640px", () => {
  beforeEach(() => {
    setNarrow(true);
    get.mockReset();
    navigate.mockReset();
    get.mockResolvedValue({
      data: {
        count: 2,
        results: [mk("t1", "blocked", "Matched word"), mk("t2", "warned", "")],
      },
    });
  });
  afterEach(() => {
    window.matchMedia = original;
  });

  it("one card per matched request, rule first, action pill, filters kept", async () => {
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    const cards = await screen.findAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(2);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(within(cards[0]).getByText("Blocked")).toBeInTheDocument();
    expect(within(cards[0]).getByText(/Matched word/)).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toBeVisible();
  });

  it("a tap opens the request in the logs", async () => {
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    const cards = await screen.findAllByTestId("stacked-row-card");
    fireEvent.click(cards[0].querySelector('[role="button"]'));
    expect(navigate).toHaveBeenCalledWith(expect.stringContaining("req-t1"));
  });

  it("desktop keeps the grid", async () => {
    setNarrow(false);
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    expect(await screen.findByTestId("row-t1")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-card")).toBeNull();
  });
});
