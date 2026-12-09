// At 390 px the Tracing projects list cuts long project names to one line.
// The whole name must read on hover and while the name cell holds keyboard
// focus, and the pager must end clear of the Falcon launcher in the
// bottom-right corner (the same inline-end gutter the trace, span and
// session pagers keep: max(16px, --fa-fab-gutter)).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme } from "@mui/material/styles";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { FAB_GUTTER_PB } from "src/sections/common/ux/useFabGutter";

const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: { get: axiosGetMock },
  endpoints: {
    project: { projectObserveList: "/tracer/project/list_projects/" },
  },
}));

vi.mock("./TagEditor", () => ({ default: () => <div>tags</div> }));

import ObserveListView from "./ObserveListView";

const theme = createTheme();

const LONG_NAME =
  "customer-support-agent-production-eu-west-1-canary-rollout-2026";

const respondWith = (table) =>
  axiosGetMock.mockResolvedValue({
    data: {
      status: true,
      result: {
        table,
        metadata: {
          total_rows: table.length,
          total_pages: 1,
          page_number: 0,
          page_size: 25,
        },
      },
    },
  });

const renderList = async () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={queryClient}>
      <ObserveListView />
    </QueryClientProvider>,
    { theme },
  );
  await waitFor(() => expect(screen.getByText(LONG_NAME)).toBeInTheDocument());
  return utils;
};

// The rules emotion generated for an element's own css- classes.
const rulesFor = (el) => {
  const sheets = Array.from(document.querySelectorAll("style"))
    .map((s) => s.textContent)
    .join("\n");
  return Array.from(el.classList)
    .filter((c) => c.startsWith("css-"))
    .flatMap(
      (cls) => sheets.match(new RegExp(`\\.${cls}[^{]*\\{[^}]*\\}`, "g")) || [],
    );
};

let widths;

beforeEach(() => {
  axiosGetMock.mockReset();
  respondWith([
    {
      id: "p1",
      name: LONG_NAME,
      issues: 0,
      daily_volume: [],
      activity_query_complete: true,
    },
  ]);
  // The name is wider than its 390 px column.
  widths = [
    vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockReturnValue(400),
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(120),
  ];
});

afterEach(() => {
  widths.forEach((spy) => spy.mockRestore());
});

describe("Tracing projects list at 390 px", () => {
  it("shows a cut project name in full on hover", async () => {
    await renderList();

    fireEvent.mouseEnter(screen.getByText(LONG_NAME));

    expect(await screen.findByRole("tooltip")).toHaveTextContent(LONG_NAME);
  });

  it("shows a cut project name in full while its cell holds keyboard focus", async () => {
    const { container } = await renderList();
    const cell = container
      .querySelector('[data-id="p1"]')
      .querySelector('.MuiDataGrid-cell[data-field="name"]');

    act(() => {
      cell.dispatchEvent(new FocusEvent("focus"));
    });

    expect(await screen.findByRole("tooltip")).toHaveTextContent(LONG_NAME);
  });

  it("keeps the pager clear of the assistant launcher", async () => {
    await renderList();

    const pager = screen.getByRole("button", {
      name: "Next page",
    }).parentElement;
    let el = pager;
    let found = false;
    while (el && el !== document.body && !found) {
      found = rulesFor(el).some(
        (rule) =>
          rule.includes("padding-inline-end") && rule.includes(FAB_GUTTER_PB),
      );
      el = el.parentElement;
    }
    expect(found).toBe(true);
  });
});
