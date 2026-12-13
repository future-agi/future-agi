import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import AlertsListView from "../components/AlertsListView/AlertsListView";
import { resetAlertStoreState } from "../store/useAlertStore";
import { resetAlertFilterStoreState } from "../store/useAlertFilterStore";

vi.mock("../components/AlertsListView/Actions", () => ({
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/AlertsSheetView", () => ({
  default: () => null,
}));

// A name far longer than the Issues column: it ends in an ellipsis on
// desktop and is clamped to two lines on phones.
const LONG_NAME =
  "Checkout spans with a very long alert name that keeps going past the column and ends with west-prod-01";
const ALERT = {
  id: "alert-long",
  name: LONG_NAME,
  metric_type: "Span response time",
  status: "Healthy",
};

let client;

function renderList({ phone = false } = {}) {
  window.matchMedia.mockImplementation((query) => ({
    matches: phone && /max-width:\s*599\.95px/.test(query),
    media: query,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
  }));
  render(
    <QueryClientProvider client={client}>
      <AlertsListView />
    </QueryClientProvider>,
  );
}

const findName = async () => {
  await screen.findByText("Span response time");
  return document.querySelector(`[data-alert-row-id="${ALERT.id}"]`);
};

beforeEach(() => {
  resetAlertStoreState();
  resetAlertFilterStoreState();
  vi.spyOn(axios, "get").mockResolvedValue({
    data: {
      result: {
        table: [ALERT],
        metadata: { total_rows: 1 },
        column_config: [],
      },
    },
  });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  window.matchMedia.mockReset();
  resetAlertStoreState();
  resetAlertFilterStoreState();
});

describe("Alerts list full alert name", () => {
  it.each([
    ["desktop", false],
    ["phone", true],
  ])("shows the whole name in a tooltip on hover (%s)", async (_l, phone) => {
    renderList({ phone });
    const name = await findName();
    expect(name).not.toBeNull();

    fireEvent.mouseOver(name);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(LONG_NAME);
    fireEvent.mouseLeave(name);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  });

  it.each([
    ["desktop", false],
    ["phone", true],
  ])(
    "shows the whole name when its cell takes keyboard focus (%s)",
    async (_l, phone) => {
      renderList({ phone });
      const name = await findName();
      const row = name.closest('[role="row"]');
      const checkboxCell = row.querySelector('[data-field="__check__"]');
      expect(checkboxCell).not.toBeNull();

      // Arrow keys move the grid's focus from the selection cell onto the
      // name, as a keyboard user reaches it.
      fireEvent.mouseDown(checkboxCell);
      fireEvent.mouseUp(checkboxCell);
      await waitFor(() =>
        expect(checkboxCell).toContainElement(document.activeElement),
      );
      fireEvent.keyDown(document.activeElement, { key: "ArrowRight" });
      await waitFor(() => expect(name).toHaveFocus());
      const tooltip = await screen.findByRole("tooltip");
      expect(tooltip).toHaveTextContent(LONG_NAME);
      act(() => name.blur());
      await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    },
  );

  it("names the row and its focusable name with the whole alert name", async () => {
    renderList({ phone: true });
    const name = await findName();

    // The grid moves keyboard focus onto the name itself (its roving
    // tabindex), so a screen reader announces the whole name there.
    expect(name).toHaveAttribute("tabindex");
    expect(name).toHaveAttribute("aria-label", LONG_NAME);
    expect(name).toHaveAccessibleName(LONG_NAME);
    const row = name.closest('[role="row"]');
    expect(row).not.toBeNull();
    expect(row).toHaveAccessibleName(expect.stringContaining(LONG_NAME));
  });
});
