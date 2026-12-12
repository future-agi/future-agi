import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HelmetProvider } from "react-helmet-async";
import { render, screen, within } from "src/utils/test-utils";

import RequestTable from "../RequestTable";
import { GatewayPageFrame } from "../../components/frame";
import { mountedGrids } from "./fakeAgGrid";

// At 390 px the Logs list is cards. Every gateway page ends with a box that
// keeps its last row clear of the floating Ask AI button (GatewayPageFrame,
// data-clearance="floating-button"). The box has to sit after the cards, in
// flow: if the box that holds the cards can be squeezed to the room left on
// the screen, the cards run out of it, and the clearance box, laid out right
// after the squeezed box, lies over the last cards and takes their taps. A
// "Refused by Run guard" card then could not be opened.

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));

const row = (id, extra = {}) => ({
  id,
  request_id: `r-${id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  is_error: false,
  latency_ms: 120,
  cost: "0.000005",
  started_at: "2026-11-20T10:00:00Z",
  ...extra,
});

const RUN_GUARD = row("run-guard", {
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: "tool_denied",
  error_source: "gateway",
  error_category: "denied",
  latency_ms: 0,
  cost: "0",
  metadata: {
    mcp_tool: "mock__delete_file",
    mcp_server_id: "mock",
    denied_by: "run_guard",
    request_kind: "mcp_tool_call",
  },
});

const ROWS = [row("a"), row("b"), row("c"), RUN_GUARD];

vi.mock("../hooks/useRequestLogs", () => ({
  default: () => ({
    data: { results: ROWS, count: ROWS.length },
    isLoading: false,
    error: null,
    refetch: () => {},
  }),
}));

const setWindowWidth = (width) =>
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    writable: true,
    value: width,
  });

const originalMatchMedia = window.matchMedia;
const originalWidth = window.innerWidth;
const media = (width) =>
  vi.fn((query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    return {
      matches:
        (!max || width <= Number(max[1])) && (!min || width >= Number(min[1])),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  });

const useWidth = (width) => {
  setWindowWidth(width);
  window.matchMedia = media(width);
};

beforeEach(() => useWidth(390));
afterEach(() => {
  window.matchMedia = originalMatchMedia;
  setWindowWidth(originalWidth);
});

const renderLogs = () =>
  render(
    <HelmetProvider>
      <GatewayPageFrame title="Request logs" testId="page">
        <RequestTable
          filters={{}}
          setFilter={vi.fn()}
          setFilters={vi.fn()}
          onSelectLog={vi.fn()}
        />
      </GatewayPageFrame>
    </HelmetProvider>,
  );

const isZero = (value) => value === "0" || value === "0px";

// A flex item with visible overflow that may end up shorter than its
// content: a zero minimum height, and either a zero basis or room to shrink.
// Its content then runs past its end, under whatever is laid out next.
const squeezable = (el) => {
  const style = window.getComputedStyle(el);
  const parent = window.getComputedStyle(el.parentElement);
  if (!/flex/.test(parent.display)) return false;
  if (style.overflow && style.overflow !== "visible") return false;
  if (!isZero(style.minHeight)) return false;
  const basisIsContent = ["", "auto", "content"].includes(style.flexBasis);
  return !(style.flexShrink === "0" && basisIsContent);
};

const clearanceOf = (page) =>
  page.querySelector('[data-clearance="floating-button"]');

describe("Logs at 390 px: the floating-button room is below the cards", () => {
  it("lays the room out after the list, in flow, never positioned over it", () => {
    renderLogs();
    const list = screen.getByRole("list", { name: "Requests" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(ROWS.length);
    const room = clearanceOf(screen.getByTestId("page"));
    expect(room).not.toBeNull();

    // In flow: not an overlay, and not a box that takes taps over the rows.
    const style = window.getComputedStyle(room);
    expect(["absolute", "fixed", "sticky"]).not.toContain(style.position);
    expect(room).toBeEmptyDOMElement();
    expect(room.contains(list)).toBe(false);
    // After the list, and after its last card.
    const cards = within(list).getAllByRole("listitem");
    const last = cards[cards.length - 1];
    expect(
      // eslint-disable-next-line no-bitwise
      last.compareDocumentPosition(room) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // The room and the list share the frame's content box.
    expect(room.parentElement.contains(list)).toBe(true);
  });

  it("keeps the Run guard card uncovered: no box between the cards and the room can be squeezed under them", () => {
    renderLogs();
    const list = screen.getByRole("list", { name: "Requests" });
    const guardCard = within(list)
      .getAllByRole("listitem")
      .find((li) => li.textContent.includes("mock__delete_file"));
    expect(guardCard).toBeTruthy();
    expect(within(guardCard).getByRole("button")).toBeInTheDocument();

    const content = clearanceOf(screen.getByTestId("page")).parentElement;
    const squeezed = [];
    for (let el = list; el && el !== content; el = el.parentElement) {
      if (squeezable(el)) {
        const s = window.getComputedStyle(el);
        squeezed.push(
          `${el.className}: min-height ${s.minHeight}, flex ${s.flexGrow} ${s.flexShrink} ${s.flexBasis || "auto"}`,
        );
      }
    }
    expect(squeezed).toEqual([]);
  });

  it("at 1280 px the grid still fills the page and scrolls inside itself", () => {
    useWidth(1280);
    renderLogs();
    expect(screen.queryByRole("list", { name: "Requests" })).toBeNull();
    expect(mountedGrids().length).toBeGreaterThan(0);
    const content = clearanceOf(screen.getByTestId("page")).parentElement;
    const table = content.firstElementChild;
    const style = window.getComputedStyle(table);
    expect(isZero(style.minHeight)).toBe(true);
    expect(style.flexGrow).toBe("1");
  });
});
