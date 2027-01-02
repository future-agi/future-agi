/* eslint-disable react/prop-types */
import { useState } from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { renderWithRouter, screen, within } from "src/utils/test-utils";
import ObserveToolbar from "../ObserveToolbar";

const capabilities = vi.hoisted(() => ({ denied: new Set() }));

// At 390 the trace list toolbar is one row: search, a Filter icon with the
// active-filter count and a labelled More. The rest sits in the sheet.
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSTANT_EVAL: "instant_eval", INSIGHTS: "insights" },
  useFeatureDenied: (feature) => capabilities.denied.has(feature),
}));
vi.mock("../TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../BulkActionsBar", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../tabStore", () => ({
  useTabStoreShallow: (selector) => selector({ openCreateModal: vi.fn() }),
}));

const originalMatchMedia = window.matchMedia;

// matchMedia answered for a viewport `width` px wide: every min-width and
// max-width condition of the query must hold (useMediaQuery asks, e.g.,
// "(max-width:1535.95px)" for theme.breakpoints.down("xl")).
const setViewport = (width) => {
  window.matchMedia = vi.fn().mockImplementation((query) => {
    const conditions = [...query.matchAll(/(min|max)-width:\s*([\d.]+)px/g)];
    const matches =
      conditions.length > 0 &&
      conditions.every(([, kind, px]) =>
        kind === "min" ? width >= Number(px) : width <= Number(px),
      );
    return {
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  });
};

afterEach(() => {
  capabilities.denied = new Set();
  window.matchMedia = originalMatchMedia;
  window.history.replaceState({}, "", "/");
});

const baseProps = {
  inline: true,
  mode: "traces",
  dateLabel: "Past 7D",
  dateFilter: { dateOption: "7D" },
  columns: [],
  cellHeight: "Short",
  viewMode: "graph",
  selectedCount: 0,
  isFilterOpen: false,
  onFilterToggle: () => {},
  canSaveView: true,
  onAddEvals: () => {},
};

function TracesToolbar(props) {
  const [groupBy, setGroupBy] = useState("trace");
  return (
    <ObserveToolbar
      {...baseProps}
      groupBy={groupBy}
      onGroupByChange={setGroupBy}
      {...props}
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

const moreButton = () =>
  screen.getByRole("button", { name: "More view actions" });

describe("Trace list toolbar on a 390px phone", () => {
  it("shows a Filter icon with the number of active filters", () => {
    setViewport(390);
    renderToolbar({
      hasActiveFilter: true,
      activeFilterCount: 2,
      onInputOutputSearchChange: vi.fn(),
    });
    const filter = screen.getByRole("button", { name: "Filter, 2 active" });
    expect(filter).toHaveTextContent("2");
    // An icon with a count, not a worded pill.
    expect(filter).not.toHaveTextContent("Filter");
  });

  it("labels the More button in words", () => {
    setViewport(390);
    renderToolbar({ onInputOutputSearchChange: vi.fn() });
    expect(moreButton()).toHaveTextContent("More");
  });

  it("keeps search, Filter and More on one row and the rest in the sheet", async () => {
    const user = userEvent.setup();
    setViewport(390);
    renderToolbar({
      onToggleBookmarked: vi.fn(),
      onInputOutputSearchChange: vi.fn(),
      onInstantEval: vi.fn(),
    });
    const row = moreButton().closest(".MuiStack-root");
    expect(getComputedStyle(row).flexWrap).toBe("nowrap");
    for (const name of ["Past 7D", "Evaluate", "Bookmarked", "Display"]) {
      expect(within(row).queryByRole("button", { name })).toBeNull();
    }
    await user.click(moreButton());
    const sheet = await screen.findByRole("dialog", {
      name: "Trace list options",
    });
    expect(within(sheet).getByText(/Date range/)).toBeInTheDocument();
    expect(within(sheet).getByText("Bookmarked")).toBeInTheDocument();
    expect(within(sheet).getByText("Display")).toBeInTheDocument();
    expect(within(sheet).getByText("Add evaluators")).toBeInTheDocument();
  });

  it("names no internal model in the Evaluate actions", async () => {
    const user = userEvent.setup();
    setViewport(390);
    renderToolbar({ onInstantEval: vi.fn() });
    await user.click(moreButton());
    const sheet = await screen.findByRole("dialog", {
      name: "Trace list options",
    });
    expect(sheet.textContent).not.toMatch(/\bJev\b/);
    expect(
      within(sheet).getByText(
        "Ask AI about these traces: get an answer for a sample or every trace in view.",
      ),
    ).toBeInTheDocument();
  });

  it("marks Sort into topics as Enterprise when Insights is denied", async () => {
    const user = userEvent.setup();
    capabilities.denied = new Set(["insights"]);
    setViewport(390);
    renderToolbar({
      topicsHref: "/dashboard/insights/project-1/topics",
    });
    await user.click(moreButton());
    const sheet = await screen.findByRole("dialog", {
      name: "Trace list options",
    });
    const link = within(sheet).getByRole("link", { name: /Sort into topics/ });
    expect(link).toHaveAttribute(
      "href",
      "/dashboard/insights/project-1/topics",
    );
    expect(within(link).getByText("Enterprise")).toBeInTheDocument();
  });
});
