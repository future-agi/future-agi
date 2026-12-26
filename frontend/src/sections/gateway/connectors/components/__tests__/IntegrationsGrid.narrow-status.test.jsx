import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import IntegrationsGrid from "../IntegrationsGrid";

vi.mock("@mui/material/useMediaQuery", () => ({ default: () => true }));
vi.mock("ag-grid-react", () => import("../../__tests__/ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(cleanup);

const BITBUCKET = {
  id: "bitbucket",
  name: "Bitbucket",
  status: "available",
  vendor: { name: "Atlassian" },
  tags: ["git"],
  providers: [
    {
      id: "api-key",
      credential: { mode: "shared", kind: "api_key", label: "API key" },
    },
  ],
  servers: [],
};

const CALENDAR = {
  id: "google-calendar",
  name: "Google Calendar",
  group: "google",
  status: "coming_soon",
};

const statusRow = () => screen.getByTestId("row-google-calendar");

describe("the catalog row at 390 px", () => {
  it("shows a setup cue separate from status when connectors are off", () => {
    const onOpen = vi.fn();
    render(
      <IntegrationsGrid
        apps={[BITBUCKET]}
        canConnect
        connectorsOff
        onOpen={onOpen}
      />,
    );
    const row = within(screen.getByTestId("row-bitbucket"));
    expect(row.getByText("No connection shown")).toBeVisible();
    fireEvent.click(row.getByText("View setup"));
    expect(onOpen).toHaveBeenCalledExactlyOnceWith(BITBUCKET);
  });

  it("makes the held status part of the tap target and retains the workaround", () => {
    const onOpen = vi.fn();
    render(<IntegrationsGrid apps={[CALENDAR]} canConnect onOpen={onOpen} />);
    const row = within(statusRow());
    expect(row.getByText("View details")).toBeVisible();
    expect(
      row.getByRole("link", { name: "Use a custom MCP server" }),
    ).toHaveAttribute("href", expect.stringContaining("tab=servers"));
    fireEvent.click(row.getByText("Not available in this release"));
    expect(onOpen).toHaveBeenCalledExactlyOnceWith(CALENDAR);
  });

  it("keeps a held app's search match visible alongside its workaround", () => {
    const app = { ...CALENDAR, tags: ["planner"] };
    render(
      <IntegrationsGrid
        apps={[app]}
        search="planner"
        canConnect
        onOpen={() => {}}
      />,
    );
    const row = within(statusRow());
    expect(row.getByText("Matches tag: planner")).toBeVisible();
    expect(
      row.getByRole("link", { name: "Use a custom MCP server" }),
    ).toBeVisible();
    expect(row.getByText("View details")).toBeVisible();
  });

  it.each(["Enter", " "])(
    "opens a held app from the keyboard with %j",
    async (key) => {
      const onOpen = vi.fn();
      render(<IntegrationsGrid apps={[CALENDAR]} onOpen={onOpen} />);
      const action = within(statusRow()).getByRole("button", {
        name: "View details for Google Calendar",
      });
      expect(action).toBeVisible();
      action.focus();
      await userEvent.keyboard(key === "Enter" ? "{Enter}" : "[Space]");
      expect(onOpen).toHaveBeenCalledExactlyOnceWith(CALENDAR);
    },
  );

  it("reads No connection shown for an Owner or Admin too, with no Connect button", () => {
    render(
      <IntegrationsGrid apps={[BITBUCKET]} canConnect onOpen={() => {}} />,
    );
    const row = screen.getByTestId("row-bitbucket");
    expect(within(row).getByText("No connection shown")).toBeInTheDocument();
    expect(within(row).queryByRole("button", { name: /Connect/ })).toBeNull();
  });

  it("wraps the match reason under the name rather than cutting it", () => {
    render(
      <IntegrationsGrid apps={[BITBUCKET]} search="git" onOpen={() => {}} />,
    );
    const row = screen.getByTestId("row-bitbucket");
    const line = within(row).getByText("Matches tag: git");
    const style = window.getComputedStyle(line);
    expect(style.whiteSpace).not.toBe("nowrap");
    expect(style.textOverflow).not.toBe("ellipsis");
  });
});

it.each([true, false])(
  "opens one available app from each visible mobile row action with canConnect=%s",
  async (canConnect) => {
    const onOpen = vi.fn();
    render(
      <IntegrationsGrid
        apps={[BITBUCKET]}
        canConnect={canConnect}
        onOpen={onOpen}
      />,
    );
    const row = within(screen.getByTestId("row-bitbucket"));
    const cue = row.getByRole("button", { name: "View details for Bitbucket" });
    expect(cue).toBeVisible();
    for (const activate of [
      () => fireEvent.click(cue),
      () => userEvent.keyboard("{Enter}"),
      () => userEvent.keyboard("[Space]"),
    ]) {
      onOpen.mockClear();
      cue.focus();
      await activate();
      expect(onOpen).toHaveBeenCalledExactlyOnceWith(BITBUCKET);
    }
  },
);
