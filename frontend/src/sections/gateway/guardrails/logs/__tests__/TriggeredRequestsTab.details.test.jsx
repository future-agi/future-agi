import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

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

const log = (id, extra = {}) => ({
  id,
  request_id: `req_${id}`,
  model: "gpt-4o-mini",
  started_at: "2026-11-20T10:00:12Z",
  status_code: 200,
  ...extra,
});
const matched = (id, action) =>
  log(id, {
    guardrail_triggered: true,
    metadata: { guardrail_name: "pii-detection", guardrail_action: action },
  });

const pressAction = (name) =>
  fireEvent.click(
    within(screen.getByRole("group", { name: "Action" })).getByRole("button", {
      name,
    }),
  );

// The header gives the total of matched requests, and "N of M" when a filter
// narrows the rows, while still counting only requests that matched a rule.
describe("Guardrails logs: N of M total", () => {
  beforeEach(() => {
    get.mockReset();
  });

  it("shows the total when nothing is filtered and every row is loaded", async () => {
    get.mockResolvedValue({
      data: {
        count: 3,
        results: [
          matched("a1", "blocked"),
          matched("a2", "warned"),
          matched("a3", "warned"),
        ],
      },
    });
    renderPage(<TriggeredRequestsTab />);
    expect(
      await screen.findByText("3 requests matched a rule"),
    ).toBeInTheDocument();
  });

  it("shows N of M when a filter narrows the rows", async () => {
    get.mockResolvedValue({
      data: {
        count: 3,
        results: [
          matched("a1", "blocked"),
          matched("a2", "warned"),
          matched("a3", "warned"),
        ],
      },
    });
    renderPage(<TriggeredRequestsTab />);
    await screen.findByTestId("row-a1");
    pressAction("Blocked");
    expect(
      screen.getByText("1 of 3 requests that matched a rule"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("row-a2")).toBeNull();
    pressAction("All actions");
    expect(screen.getByText("3 requests matched a rule")).toBeInTheDocument();
  });

  it("keeps the server total when a page also held requests that matched nothing, minus those", async () => {
    get.mockResolvedValue({
      data: {
        count: 40,
        results: [
          matched("a1", "blocked"),
          matched("a2", "warned"),
          log("n1", { guardrail_triggered: false, metadata: {} }),
        ],
      },
    });
    renderPage(<TriggeredRequestsTab />);
    expect(
      await screen.findByText(
        "The 2 most recent of 39 requests that matched a rule",
      ),
    ).toBeInTheDocument();
    // Header and rows agree: the unmatched request is neither listed nor counted.
    expect(screen.getByTestId("row-a1")).toBeInTheDocument();
    expect(screen.getByTestId("row-a2")).toBeInTheDocument();
    expect(screen.queryByTestId("row-n1")).toBeNull();

    pressAction("Warned");
    expect(
      screen.getByText(
        "1 of the 2 most recent of 39 requests that matched a rule",
      ),
    ).toBeInTheDocument();
  });

  it("counts only matched rows when the whole list is on the page", async () => {
    get.mockResolvedValue({
      data: {
        count: 3,
        results: [
          matched("a1", "blocked"),
          matched("a2", "warned"),
          log("n1", { guardrail_triggered: false, metadata: {} }),
        ],
      },
    });
    renderPage(<TriggeredRequestsTab />);
    expect(
      await screen.findByText("2 requests matched a rule"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("row-n1")).toBeNull();
    pressAction("Warned");
    expect(
      screen.getByText("1 of 2 requests that matched a rule"),
    ).toBeInTheDocument();
  });
});
