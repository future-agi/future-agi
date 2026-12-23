import React from "react";
import { createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, within } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { localZoneName } from "../utils/timeZone";
import RequestTable from "./RequestTable";
import { BUILTIN_COLUMNS } from "./columns/columnModel";
import { GATEWAY_BY_ID } from "./columns/gatewayColumns";
import { mountedGrids } from "./__tests__/fakeAgGrid";
import { columnOf } from "./__tests__/gridFit";

vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));
// These tests cover run links as the routed Runs pages take them. RunLink.test
// covers a hidden Runs page (shell/page-status.js), as in this build.
vi.mock("../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

const list = vi.hoisted(() => ({ rows: [] }));
vi.mock("./hooks/useRequestLogs", () => ({
  default: () => ({ data: { results: list.rows, count: list.rows.length } }),
}));

const props = {
  filters: {},
  setFilter: vi.fn(),
  setFilters: vi.fn(),
  onSelectLog: vi.fn(),
  columns: [BUILTIN_COLUMNS[0], GATEWAY_BY_ID.get("gateway:agentRunId")],
};

const at = (day, minute) =>
  new Date(2026, 10, day, 3, minute, 12).toISOString();
const newer = {
  id: "newer",
  agent_run_id: "run-checkout-a1",
  started_at: at(24, 50),
};
const earlier = { ...newer, id: "earlier", started_at: at(23, 42) };
const grid = () => within(screen.getByTestId("ag-grid"));
const runLabels = () =>
  grid()
    .getAllByRole("link")
    .map((link) => link.textContent);

afterEach(() => vi.restoreAllMocks());

describe("Logs Run column labels and styling", () => {
  it("shows a neutral label without exposing run references in text, titles or link names", () => {
    const otherRun = { ...earlier, agent_run_id: "run-checkout-second" };
    list.rows = [newer, otherRun];
    render(<RequestTable {...props} />);
    const links = grid().getAllByRole("link");
    for (const link of links) {
      expect(link).toHaveTextContent(/^Unnamed run$/);
      expect(link).not.toHaveAttribute("title");
      expect(link).toHaveAccessibleName("Open run (unnamed)");
      expect(link.querySelector("time")).toBeNull();
    }
    expect(links[0].getAttribute("href")).not.toBe(
      links[1].getAttribute("href"),
    );
  });

  it("does not print an already short reference in full", () => {
    list.rows = [{ ...newer, agent_run_id: "a1" }];
    render(<RequestTable {...props} />);
    const link = grid().getByRole("link");
    expect(link).toHaveTextContent(/^Unnamed run$/);
    expect(link).not.toHaveAttribute("title");
    expect(link).toHaveAccessibleName("Open run (unnamed)");
  });

  it("keeps explicit run metadata when a later page does not repeat it", () => {
    vi.spyOn(Date, "now").mockReturnValue(new Date(2026, 10, 27).getTime());
    const triage = { ...earlier, id: "triage", agent_run_id: "run-triage-b2" };
    list.rows = [
      newer,
      { ...earlier, agent_run_name: " Checkout review " },
      { ...triage, agent_run_started_at: at(22, 37) },
    ];
    const { rerender } = render(<RequestTable {...props} />);
    const expected = ["Checkout review", "Run · Nov 22, 03:37 AM"];
    expect(runLabels()).toEqual([expected[0], ...expected]);

    list.rows = [newer, triage];
    rerender(
      <RequestTable {...props} filters={{ page: "2", isError: true }} />,
    );
    expect(runLabels()).toEqual(expected);
  });

  it("keeps the same neutral label across reordered and filtered rows", () => {
    list.rows = [newer, earlier];
    const { rerender } = render(<RequestTable {...props} />);
    const [reference] = runLabels();
    expect(runLabels()).toEqual([reference, reference]);

    list.rows = [earlier, newer];
    rerender(<RequestTable {...props} />);
    expect(runLabels()).toEqual([reference, reference]);

    list.rows = [newer];
    rerender(<RequestTable {...props} filters={{ isError: true }} />);
    expect(runLabels()).toEqual([reference]);
    expect(reference).toBe("Unnamed run");
  });

  it("replaces the fallback when a run name becomes available", () => {
    const enriched = {
      ...earlier,
      agent_run_name: "Checkout review",
      agent_run_started_at: at(22, 37),
    };
    list.rows = [newer];
    const { rerender } = render(<RequestTable {...props} />);
    expect(runLabels()).toEqual(["Unnamed run"]);

    list.rows = [enriched];
    rerender(<RequestTable {...props} filters={{ isError: true }} />);
    expect(runLabels()).toEqual(["Checkout review"]);

    list.rows = [enriched, newer];
    rerender(<RequestTable {...props} />);
    expect(runLabels()).toEqual(["Checkout review", "Checkout review"]);
  });

  it("uses the dated run start, not the request time", () => {
    vi.spyOn(Date, "now").mockReturnValue(new Date(2026, 10, 27).getTime());
    const runMetadataById = new Map([
      [newer.agent_run_id, { startedAt: at(22, 37) }],
    ]);
    list.rows = [newer, earlier];
    const { rerender } = render(
      <RequestTable {...props} runMetadataById={runMetadataById} />,
    );
    const label = "Run · Nov 22, 03:37 AM";
    expect(runLabels()).toEqual([label, label]);
    const time = grid().getAllByRole("link")[0].querySelector("time");
    expect(time).toHaveAttribute("datetime", at(22, 37));
    expect(time).toHaveAttribute(
      "title",
      `Nov 22, 2026, 03:37:12 AM ${localZoneName()}`,
    );

    list.rows = [earlier];
    rerender(
      <RequestTable
        {...props}
        filters={{ page: "2" }}
        runMetadataById={runMetadataById}
      />,
    );
    expect(runLabels()).toEqual([label]);
  });

  it("shows a compact start time with the full date and time on hover for a run that started today", () => {
    vi.spyOn(Date, "now").mockReturnValue(new Date(2026, 10, 24, 8).getTime());
    list.rows = [newer];
    const runMetadataById = new Map([
      [newer.agent_run_id, { startedAt: at(24, 37) }],
    ]);
    render(<RequestTable {...props} runMetadataById={runMetadataById} />);
    expect(runLabels()).toEqual(["Run · 03:37 AM"]);
    const time = grid().getByRole("link").querySelector("time");
    expect(time).toHaveAttribute("datetime", at(24, 37));
    expect(time).toHaveAttribute(
      "title",
      `Nov 24, 2026, 03:37:12 AM ${localZoneName()}`,
    );
  });

  it("combines supplied run metadata with usable metadata observed in logs", () => {
    list.rows = [{ ...newer, agent_run_name: "Checkout review" }];
    const runMetadataById = new Map([
      [newer.agent_run_id, { name: newer.agent_run_id, startedAt: at(22, 37) }],
    ]);
    render(<RequestTable {...props} runMetadataById={runMetadataById} />);
    const link = grid().getByRole("link", { name: "Checkout review" });
    expect(link.closest("td").querySelector("time")).toHaveAttribute(
      "datetime",
      at(22, 37),
    );
  });

  it("prefers a supplied name or label over the run start", () => {
    const triage = { ...earlier, id: "triage", agent_run_id: "run-triage-b2" };
    const runMetadataById = new Map([
      [newer.agent_run_id, { name: "Checkout review", startedAt: at(22, 37) }],
      [triage.agent_run_id, { label: "Triage", startedAt: at(23, 28) }],
    ]);
    list.rows = [newer, triage];
    render(<RequestTable {...props} runMetadataById={runMetadataById} />);
    expect(runLabels()).toEqual(["Checkout review", "Triage"]);
    const cell = grid()
      .getByRole("link", { name: "Checkout review" })
      .closest("td");
    const time = cell.querySelector("time");
    expect(time).toHaveAttribute("datetime", at(22, 37));
    expect(time).toHaveAttribute(
      "title",
      `Nov 22, 2026, 03:37:12 AM ${localZoneName()}`,
    );
  });

  it("adds a run start learned after the run name and keeps it across pages", () => {
    list.rows = [{ ...newer, agent_run_name: "Checkout review" }];
    const { rerender } = render(<RequestTable {...props} />);
    const cell = () =>
      grid().getByRole("link", { name: "Checkout review" }).closest("td");
    expect(cell().querySelector("time")).toBeNull();

    list.rows = [{ ...earlier, agent_run_started_at: at(22, 37) }];
    rerender(<RequestTable {...props} filters={{ page: "2" }} />);
    expect(cell().querySelector("time")).toHaveAttribute(
      "datetime",
      at(22, 37),
    );

    list.rows = [newer];
    rerender(<RequestTable {...props} filters={{ page: "3" }} />);
    expect(cell().querySelector("time")).toHaveAttribute(
      "datetime",
      at(22, 37),
    );
  });

  it("lets Tab reach the run link and Copy run reference inside the cell", () => {
    list.rows = [newer];
    render(<RequestTable {...props} />);
    const [mountedGrid] = mountedGrids();
    const { suppressKeyboardEvent } = columnOf(
      mountedGrid,
      "gateway:agentRunId",
    );
    const link = grid().getByRole("link");
    const copy = grid().getByRole("button", { name: "Copy run reference" });
    const cell = link.closest("td");
    cell.classList.add("ag-cell");

    const tabFrom = (target, shiftKey = false) => {
      const event = { key: "Tab", shiftKey, target, preventDefault: vi.fn() };
      let handled;
      act(() => {
        handled = suppressKeyboardEvent({ event });
      });
      expect(event.preventDefault).toHaveBeenCalledTimes(handled ? 1 : 0);
      return handled;
    };

    expect(tabFrom(cell)).toBe(true);
    expect(link).toHaveFocus();
    expect(tabFrom(link)).toBe(true);
    expect(copy).toHaveFocus();
    expect(tabFrom(copy)).toBe(false);
    expect(tabFrom(copy, true)).toBe(true);
    expect(link).toHaveFocus();
    expect(tabFrom(link, true)).toBe(false);
    expect(tabFrom(cell, true)).toBe(true);
    expect(copy).toHaveFocus();
  });

  it.each(["light", "dark"])("uses the theme link colour in %s", (mode) => {
    list.rows = [newer];
    const theme = createTheme({ palette: palette(mode) });
    render(<RequestTable {...props} />, { theme });
    expect(grid().getByRole("link")).toHaveStyle({
      color: theme.palette.text.link,
    });
  });
});
