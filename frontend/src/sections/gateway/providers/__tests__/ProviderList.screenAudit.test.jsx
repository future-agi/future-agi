// The Providers screen audit: the table grows to its rows, the status rule
// is a tooltip, not a paragraph, columns fit their text, plain-text cells sit
// on the row's centre line, Edit and Remove live in a "⋯" menu, the key hint
// is plain text, Too few requests is an outlined ring, and the real figures
// stand out from the zeros and dashes.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import ProviderList from "../ProviderList";
import { lastGrid } from "./grid-mock";
import {
  PROVIDER_STATUS,
  PROVIDER_STATUS_RULE_SHORT,
  isQuietValue,
  providerStatusBreakdown,
  providerStatusRule,
} from "../provider-rows";

vi.mock("ag-grid-react", async () => await import("./grid-mock"));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("../hooks/useGatewayConfig", () => ({
  isSavedButNotApplied: () => false,
  useRemoveProvider: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../AddProviderDialog", () => ({ default: () => null }));
vi.mock("../ProviderDetailDrawer", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ row }) => (row ? <div data-testid="provider-drawer" /> : null),
}));

const row = {
  id: "openai",
  name: "openai",
  displayName: "OpenAI",
  status: "too_few",
  baseUrl: "https://api.openai.com/v1",
  apiFormat: "openai",
  models: ["gpt-4o"],
  requests: 0,
  config: {},
};

const renderList = (props = {}) =>
  render(
    <ProviderList
      rows={[row]}
      loading={false}
      gatewayId="gw"
      canWrite
      {...props}
    />,
  );

const column = (colId) =>
  lastGrid.props.columnDefs.find((c) => c.colId === colId);

describe("Providers screen audit", () => {
  it("grows the table to its rows instead of scrolling inside 240 px", () => {
    renderList();
    expect(lastGrid.props.domLayout).toBe("autoHeight");
  });

  it("keeps a short status rule visible, the full rule on the info icon", async () => {
    const user = userEvent.setup();
    renderList({ managedOffered: false });
    const rule = providerStatusRule({ managedOffered: false });
    expect(screen.getByTestId("providers-status-rule-short")).toHaveTextContent(
      PROVIDER_STATUS_RULE_SHORT,
    );
    expect(screen.queryByText(rule)).toBeNull();
    // No header carries the rule: it names the operator's circuit breakers.
    expect(column("status").headerTooltip).toBeUndefined();
    await user.hover(screen.getByTestId("providers-status-rule"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(rule);
  });

  it("shows the direct-call note as one info banner", () => {
    renderList();
    const notice = screen.getByTestId("providers-direct-call-notice");
    expect(notice).toHaveClass("MuiAlert-standardInfo");
  });

  it("gives Status, Endpoint and the chips room, and a short Failures header", () => {
    renderList();
    expect(column("provider").minWidth).toBeGreaterThanOrEqual(344);
    expect(column("status").minWidth).toBeGreaterThanOrEqual(156);
    expect(column("endpoint").minWidth).toBeGreaterThanOrEqual(220);
    expect(column("endpoint").tooltipValueGetter({ value: "a/b" })).toBe("a/b");
    expect(column("recentFailures").headerName).toBe("Failures (5 min)");
    for (const id of ["latency", "errors", "recentFailures"]) {
      expect(column(id).maxWidth).toBeLessThanOrEqual(150);
    }
    expect(column("actions").width).toBe(56);
  });

  it("centres plain-text cells on the 48 px row", () => {
    renderList();
    for (const id of ["endpoint", "format", "models", "requests", "latency"]) {
      const style = column(id).cellStyle({
        value: 1,
        colDef: column(id),
        data: row,
      });
      expect(style.lineHeight).toBe("46px");
    }
  });

  it("mutes 0, — and No calls to tertiary; real figures keep the table colour", () => {
    renderList();
    const style = (id, value) =>
      column(id).cellStyle({ value, colDef: column(id), data: row });
    expect(style("requests", 0).color).toBeTruthy();
    expect(style("requests", 1284).color).toBeUndefined();
    expect(style("latency", null).color).toBe(style("requests", 0).color);
    expect(style("models", 3).color).toBeUndefined();
    expect(isQuietValue("No calls")).toBe(true);
    expect(isQuietValue("—")).toBe(true);
    expect(isQuietValue("2 of 8 calls")).toBe(false);
  });

  it("holds every row action in the ⋯ menu, Remove last", async () => {
    const user = userEvent.setup();
    renderList();
    for (const name of ["Test", "Edit", "Remove"]) {
      expect(
        screen.queryByRole("button", { name: `${name} provider openai` }),
      ).toBeNull();
    }
    await user.click(
      screen.getByRole("button", { name: "More actions for provider openai" }),
    );
    const menu = screen.getByRole("menu");
    const items = within(menu).getAllByRole("menuitem");
    expect(items.map((item) => item.getAttribute("aria-label"))).toEqual([
      "Test provider openai",
      "Details for provider openai",
      "Edit provider openai",
      "Remove provider openai",
    ]);
    expect(
      within(menu).getByRole("menuitem", { name: "Edit provider openai" }),
    ).toBeEnabled();
    expect(
      within(menu).getByRole("menuitem", { name: "Remove provider openai" }),
    ).toBeEnabled();
  });

  it("opening the menu does not open the row; View details does", async () => {
    const user = userEvent.setup();
    renderList();
    await user.click(
      screen.getByRole("button", { name: "More actions for provider openai" }),
    );
    expect(screen.queryByTestId("provider-drawer")).toBeNull();
    await user.click(
      screen.getByRole("menuitem", { name: "Details for provider openai" }),
    );
    expect(screen.getByTestId("provider-drawer")).toBeInTheDocument();
  });

  it("prints the key hint and shared surfaces as one plain meta line, no boxes", () => {
    renderList();
    expect(screen.getByTestId("provider-key-openai")).toHaveTextContent(
      "Encrypted key",
    );
    expect(screen.getByTestId("provider-meta-openai")).toHaveTextContent(
      "Encrypted key · Gateway · Evals · Prompts · Agents",
    );
  });

  it("uses the design system's two-line row and header heights", () => {
    renderList();
    expect(lastGrid.props.rowHeight).toBe(48);
    expect(lastGrid.props.headerHeight).toBe(32);
  });

  it("draws Too few requests as the outlined idle tone", () => {
    expect(PROVIDER_STATUS.too_few.tone).toBe("idle");
  });
});

describe("providerStatusBreakdown", () => {
  it("counts providers by status, what needs a look first", () => {
    expect(
      providerStatusBreakdown([
        { status: "too_few" },
        { status: "healthy" },
        { status: "too_few" },
        { status: "degraded" },
        { status: "mystery" },
      ]),
    ).toBe("1 degraded · 1 healthy · 2 too few requests · 1 unknown");
  });

  it("is empty with no rows", () => {
    expect(providerStatusBreakdown([])).toBe("");
    expect(providerStatusBreakdown(undefined)).toBe("");
  });
});
