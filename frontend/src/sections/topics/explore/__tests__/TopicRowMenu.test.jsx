import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const copied = vi.hoisted(() => vi.fn());
vi.mock("src/utils/copyToClipboard", () => ({ copyToClipboard: copied }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
// jsdom lays nothing out, so the test reads where the menu is asked to open.
const menuSpy = vi.hoisted(() => vi.fn());
vi.mock("@mui/material", async (importOriginal) => {
  const actual = await importOriginal();
  const { createElement } = await import("react");
  return {
    ...actual,
    Menu: (props) => {
      menuSpy(props);
      return createElement(actual.Menu, props);
    },
  };
});

import TopicRowMenu from "../TopicRowMenu";

const theme = createTheme({ palette: palette("light"), typography });
const topic = { id: "refund", name: "Refund status", sessions: 12500 };

// A Topics row as the live bars view lays it out: the link with the name,
// the sessions, the bar and the value (rate and change), then the ⋯ in its
// own cell. With no bar it is a row of the table or the matrix.
function Row({ bar = true, children }) {
  return (
    <div>
      <a href="/topic">
        <span>Refund status</span>
        <span>12.5k</span>
        {bar && <span className="topic-bar" />}
        <span data-testid="value">61% ↓31</span>
      </a>
      <div>{children}</div>
    </div>
  );
}
Row.propTypes = { bar: PropTypes.bool, children: PropTypes.node };

const openMenu = (props = {}, row = null) => {
  const menu = (
    <TopicRowMenu
      topic={topic}
      onOpen={vi.fn()}
      onExplain={vi.fn()}
      onCheck={vi.fn()}
      {...props}
    />
  );
  render(
    <ThemeProvider theme={theme}>
      {row ? <Row bar={row.bar}>{menu}</Row> : menu}
    </ThemeProvider>,
  );
  fireEvent.click(
    screen.getByRole("button", { name: "Refund status actions" }),
  );
  return menuSpy.mock.calls.at(-1)[0];
};

beforeEach(() => {
  menuSpy.mockClear();
});

describe("A topic row's ⋯ menu", () => {
  it("opens beside its row when the row stays marked while it is open", () => {
    const onToggle = vi.fn();
    const menu = openMenu({ live: true, onToggle });
    expect(menu.open).toBe(true);
    expect(menu.anchorOrigin).toEqual({
      vertical: "center",
      horizontal: "left",
    });
    expect(menu.transformOrigin).toEqual({
      vertical: "center",
      horizontal: "right",
    });
    expect(onToggle).toHaveBeenLastCalledWith(true);
  });

  it("keeps opening below the ⋯ on a row that is not marked", () => {
    const menu = openMenu();
    expect(menu.open).toBe(true);
    expect(menu.anchorOrigin).toEqual({
      vertical: "bottom",
      horizontal: "right",
    });
    expect(menu.transformOrigin).toEqual({
      vertical: "top",
      horizontal: "right",
    });
  });

  it("opens left of a live bar row's rate, so no rate is covered", () => {
    const menu = openMenu({ live: true, onToggle: vi.fn() }, { bar: true });
    expect(menu.open).toBe(true);
    // Its right edge meets the value cell's left edge, centred on the row.
    expect(menu.anchorEl).toBe(screen.getByTestId("value"));
    expect(menu.anchorOrigin).toEqual({
      vertical: "center",
      horizontal: "left",
    });
    expect(menu.transformOrigin).toEqual({
      vertical: "center",
      horizontal: "right",
    });
    expect(
      screen.getByRole("button", {
        name: "Refund status actions",
        hidden: true,
      }),
    ).toHaveAttribute("aria-expanded", "true");
  });

  it("keeps the menu beside the ⋯ on a row with no bar", () => {
    const menu = openMenu({ live: true, onToggle: vi.fn() }, { bar: false });
    expect(menu.anchorEl).toBe(
      screen.getByRole("button", {
        name: "Refund status actions",
        hidden: true,
      }),
    );
  });

  it("keeps the menu beside the ⋯ on a saved report's bar row", () => {
    const menu = openMenu({ onToggle: vi.fn() }, { bar: true });
    expect(menu.anchorEl).toBe(
      screen.getByRole("button", {
        name: "Refund status actions",
        hidden: true,
      }),
    );
  });

  // As the design's row menu: a new report on the topic's sessions.
  it("explains a live topic in Insights", () => {
    const onReport = vi.fn();
    openMenu({ live: true, onReport, unitsWord: "calls" });
    const item = screen.getByRole("menuitem", { name: /Explain in Insights/ });
    expect(item).toHaveTextContent("New report on these calls");
    fireEvent.click(item);
    expect(onReport).toHaveBeenCalledWith(topic);
  });

  it("offers no Explain in Insights without a way to start a report", () => {
    openMenu({ live: true });
    expect(
      screen.queryByRole("menuitem", { name: /Explain in Insights/ }),
    ).toBeNull();
  });

  it("copies a feature request from a live topic the agent has no tool for", async () => {
    copied.mockResolvedValue(true);
    openMenu({
      live: true,
      topic: {
        ...topic,
        chips: ["no_tool"],
        outcomes: { unresolved: 11000 },
      },
    });
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Copy feature request" }),
    );
    await waitFor(() => expect(copied).toHaveBeenCalledTimes(1));
    expect(copied.mock.calls[0][0]).toBe(
      "12,500 sessions asked for “Refund status” in this period and the AI could not do it (88% unresolved). The agent has no tool for it.",
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Copied a feature request for Refund status",
        { variant: "success" },
      ),
    );
  });

  it("offers no feature request on a topic the agent can serve", () => {
    openMenu({ live: true });
    expect(
      screen.queryByRole("menuitem", { name: "Copy feature request" }),
    ).toBeNull();
  });

  // As the design's row menu: its sessions in Sessions, then the changes.
  it("opens its sessions, its changes, and hides it", () => {
    const onEdit = vi.fn();
    const onHide = vi.fn();
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <TopicRowMenu
            live
            topic={topic}
            onOpen={vi.fn()}
            onExplain={vi.fn()}
            onCheck={vi.fn()}
            unitsWord="calls"
            listName="Trace"
            sessionsLink={() => "/dashboard/observe/p1/llm-tracing?topic=x"}
            onEdit={onEdit}
            onHide={onHide}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Refund status actions" }),
    );
    expect(
      screen.getByRole("menuitem", { name: "Open its calls in Trace" }),
    ).toHaveAttribute("href", "/dashboard/observe/p1/llm-tracing?topic=x");
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Rename, merge or split…" }),
    );
    expect(onEdit).toHaveBeenCalledWith(topic);
    fireEvent.click(
      screen.getByRole("button", { name: "Refund status actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Hide topic" }));
    expect(onHide).toHaveBeenCalledWith(topic);
  });

  // QA: the row of an added topic that couldn't sort said Hide topic while
  // its page says Remove topic; the server removes it either way.
  it("offers Remove topic for an added topic nothing was sorted into", () => {
    const onHide = vi.fn();
    const unsorted = { ...topic, sessions: 0, chips: ["new", "unsorted"] };
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <TopicRowMenu
            live
            topic={unsorted}
            onOpen={vi.fn()}
            onExplain={vi.fn()}
            onCheck={vi.fn()}
            onHide={onHide}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Refund status actions" }),
    );
    expect(screen.queryByRole("menuitem", { name: "Hide topic" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Remove topic" }));
    expect(onHide).toHaveBeenCalledWith(unsorted);
  });

  it("opens a sorting topic's list, which says it is still sorting", () => {
    const sorting = {
      ...topic,
      sessions: 0,
      sorting: { done: 0, total: 900, pct: 0 },
    };
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <TopicRowMenu
            live
            topic={sorting}
            onOpen={vi.fn()}
            onExplain={vi.fn()}
            onCheck={vi.fn()}
            unitsWord="sessions"
            listName="Sessions"
            sessionsLink={() => "/dashboard/observe/p1/sessions?topic=x"}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Refund status actions" }),
    );
    const item = screen.getByRole("menuitem", {
      name: "Open its sessions in Sessions",
    });
    expect(item).not.toHaveAttribute("aria-disabled", "true");
  });
});
