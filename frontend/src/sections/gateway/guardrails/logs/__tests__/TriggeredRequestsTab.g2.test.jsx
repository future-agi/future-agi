import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MockAgGrid, renderPage } from "../../__tests__/helpers";
import TriggeredRequestsTab, { ACTIONS } from "../TriggeredRequestsTab";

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

const mk = (id, date, action) => ({
  id,
  request_id: `req-${id}`,
  model: "gpt-4o-mini",
  started_at: date.toISOString(),
  status_code: 403,
  error_message: "",
  guardrail_triggered: true,
  metadata: { guardrail_name: "keyword-blocklist", guardrail_action: action },
});

const TODAY = new Date(2026, 10, 22, 6, 41, 5);
const EARLIER = new Date(2026, 10, 20, 10, 0, 12);
const LAST_YEAR = new Date(2025, 11, 3, 9, 5, 0);

describe("Guardrails > Logs, G2", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 10, 22, 12, 0, 0));
    get.mockReset();
    navigate.mockReset();
    get.mockResolvedValue({
      data: {
        count: 3,
        results: [
          mk("t1", TODAY, "blocked"),
          mk("t2", EARLIER, "warned"),
          mk("t3", LAST_YEAR, "blocked"),
        ],
      },
    });
  });
  afterEach(() => vi.useRealTimers());

  it("renders each time as a <time> in the ruled format with the full timestamp as title", async () => {
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    const r1 = await screen.findByTestId("row-t1");
    const t1 = within(r1).getByText("06:41 AM");
    expect(t1.tagName).toBe("TIME");
    expect(t1).toHaveAttribute(
      "title",
      expect.stringContaining("Nov 22, 2026, 06:41:05 AM"),
    );
    expect(t1).toHaveAttribute("datetime", TODAY.toISOString());
    expect(
      within(screen.getByTestId("row-t2")).getByText("Nov 20, 10:00 AM")
        .tagName,
    ).toBe("TIME");
    expect(
      within(screen.getByTestId("row-t3")).getByText("Dec 3, 2025, 09:05 AM")
        .tagName,
    ).toBe("TIME");
    expect(screen.queryByText(/\d{4}-\d{2}-\d{2}T/)).toBeNull();
  });

  it("the Action filter is a SegmentedFilter (group of toggle buttons), not a select", async () => {
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    await screen.findByTestId("row-t1");
    const group = screen.getByRole("group", { name: "Action" });
    const all = within(group).getByRole("button", { name: "All actions" });
    expect(all).toHaveAttribute("aria-pressed", "true");
    const warned = within(group).getByRole("button", { name: "Warned" });
    fireEvent.click(warned);
    expect(warned).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByTestId("row-t1")).toBeNull();
    expect(screen.getByTestId("row-t2")).toBeInTheDocument();
  });
});
