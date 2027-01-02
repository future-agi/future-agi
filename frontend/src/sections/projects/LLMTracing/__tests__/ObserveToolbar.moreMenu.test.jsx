/* eslint-disable react/prop-types */
import { useState } from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";
import ObserveToolbar from "../ObserveToolbar";

// On a phone the Observe toolbar is one row with search, Filter and a
// labelled More button. The options sheet keeps the date, grouping,
// Bookmarked, Display and evaluation controls reachable. From a tablet up the
// toolbar is unchanged: Bookmarked and Display stay buttons.

vi.mock("../TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../BulkActionsBar", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../tabStore", () => ({
  useTabStoreShallow: (selector) => selector({ openCreateModal: vi.fn() }),
}));

// matchMedia that answers width queries as a screen `width` px wide would.
const setScreenWidth = (width) => {
  window.matchMedia = (query) => {
    const checks = [...query.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)];
    const matches =
      checks.length > 0 &&
      checks.every(([, side, px]) =>
        side === "min" ? width >= Number(px) : width <= Number(px),
      );
    return {
      matches,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    };
  };
};

const originalMatchMedia = window.matchMedia;

// A traces view that owns its Bookmarked state, as LLMTracingView does.
function TracesToolbar({ onToggleBookmarked, onAddEvals = () => {} }) {
  const [bookmarkedOnly, setBookmarkedOnly] = useState(false);
  return (
    <ObserveToolbar
      inline
      mode="traces"
      dateLabel="Past 7D"
      dateFilter={{ dateOption: "7D" }}
      columns={[]}
      cellHeight="Short"
      viewMode="graph"
      selectedCount={0}
      isFilterOpen={false}
      groupBy="trace"
      onGroupByChange={() => {}}
      onInputOutputSearchChange={() => {}}
      onAddEvals={onAddEvals}
      bookmarkedOnly={bookmarkedOnly}
      onToggleBookmarked={() => {
        onToggleBookmarked?.();
        setBookmarkedOnly((on) => !on);
      }}
    />
  );
}

const renderToolbar = (props) =>
  renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/observe/:observeId/*"
        element={<TracesToolbar {...props} />}
      />
    </Routes>,
    { route: "/dashboard/observe/project-1/llm-tracing" },
  );

afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

describe("Observe toolbar on a phone (390 px)", () => {
  beforeEach(() => setScreenWidth(390));

  it("keeps first-reach controls in one row and the rest in More", async () => {
    const user = userEvent.setup();
    const onAddEvals = vi.fn();
    renderToolbar({ onAddEvals });
    const search = screen.getByLabelText("Search input or output");
    const filter = screen.getByRole("button", { name: "Filter" });
    const more = screen.getByRole("button", { name: "More view actions" });
    const row = more.parentElement;
    const searchGroup = search.closest(".MuiTextField-root").parentElement;
    expect(searchGroup.parentElement).toBe(row);
    expect(filter.parentElement).toBe(row);
    expect(row).toHaveStyle({
      display: "flex",
      flexDirection: "row",
      flexWrap: "nowrap",
    });
    expect(
      screen.queryByRole("button", { name: /^(?:Past )?7D$/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Evaluate" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("group", { name: "Group traces by" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Bookmarked" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Display" }),
    ).not.toBeInTheDocument();

    await user.click(more);
    const sheet = await screen.findByRole("dialog", {
      name: "Trace list options",
    });
    const dateRange = within(sheet).getByRole("group", { name: "Date range" });
    expect(dateRange).toBeVisible();
    expect(
      within(dateRange).getByRole("button", { name: "Past 7D" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      within(sheet).getByRole("group", { name: "Group traces by" }),
    ).toBeInTheDocument();
    expect(
      within(sheet).getByRole("checkbox", { name: "Bookmarked" }),
    ).toBeInTheDocument();
    expect(
      within(sheet).getByRole("button", { name: "Display" }),
    ).toBeInTheDocument();
    const evaluate = within(sheet).getByRole("group", { name: "Evaluate" });
    expect(within(evaluate).getByText("Evaluate")).toBeVisible();
    const addEvaluators = within(evaluate).getByRole("button", {
      name: /^Add evaluators\b/,
    });
    expect(addEvaluators).toBeVisible();
    await user.click(addEvaluators);
    expect(onAddEvals).toHaveBeenCalledTimes(1);
  });

  it("checks Bookmarked and disables Add evaluators in More", async () => {
    const user = userEvent.setup();
    const onToggleBookmarked = vi.fn();
    const onAddEvals = vi.fn();
    renderToolbar({ onToggleBookmarked, onAddEvals });

    await user.click(screen.getByRole("button", { name: "More view actions" }));
    const sheet = await screen.findByRole("dialog", {
      name: "Trace list options",
    });
    const bookmarked = within(sheet).getByRole("checkbox", {
      name: "Bookmarked",
    });
    expect(bookmarked).toHaveAttribute("aria-checked", "false");
    await user.click(bookmarked);
    expect(onToggleBookmarked).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Trace list options" }),
      ).not.toBeInTheDocument(),
    );

    await user.click(screen.getByRole("button", { name: "More view actions" }));
    expect(
      within(
        await screen.findByRole("dialog", { name: "Trace list options" }),
      ).getByRole("checkbox", { name: "Bookmarked" }),
    ).toHaveAttribute("aria-checked", "true");
    const add = screen.getByRole("button", { name: /Add evaluators/ });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(add).toHaveTextContent("Turn off Bookmarked to add evaluators");
    fireEvent.click(add);
    expect(onAddEvals).not.toHaveBeenCalled();
  });

  // As the desktop Evaluate menu, with Topics on: Sort into topics opens
  // the project's Topics.
  it("offers Sort into topics in the More sheet, leading to the project's Topics", async () => {
    setTopicsTabOverride(true);
    try {
      const user = userEvent.setup();
      renderToolbar();
      await user.click(
        screen.getByRole("button", { name: "More view actions" }),
      );
      const evaluate = within(
        await screen.findByRole("dialog", { name: "Trace list options" }),
      ).getByRole("group", { name: "Evaluate" });
      expect(
        within(evaluate).getByRole("link", { name: /^Sort into topics\b/ }),
      ).toHaveAttribute("href", "/dashboard/insights/project-1/topics");
    } finally {
      setTopicsTabOverride(null);
    }
  });

  it("opens the Display panel from the More sheet", async () => {
    const user = userEvent.setup();
    renderToolbar();
    expect(screen.queryByText("Group traces by")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "More view actions" }));
    await user.click(
      within(
        await screen.findByRole("dialog", { name: "Trace list options" }),
      ).getByRole("button", { name: "Display" }),
    );
    expect(await screen.findByText("Group traces by")).toBeInTheDocument();
  });
});

describe("Observe toolbar from a tablet up (1440 px)", () => {
  beforeEach(() => setScreenWidth(1440));

  it("keeps Bookmarked and Display as toolbar buttons, with no More menu", () => {
    renderToolbar();
    expect(
      screen.getByRole("button", { name: "Bookmarked" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Display" })).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "More" }),
    ).not.toBeInTheDocument();
  });
});
