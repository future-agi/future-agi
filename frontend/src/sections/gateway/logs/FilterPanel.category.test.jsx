import React from "react";
import { describe, expect, it, vi } from "vitest";
import {
  renderWithRouter,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import FilterPanel from "./FilterPanel";
import useFilters from "./hooks/useFilters";
import { requestLogQueryParams } from "./hooks/useRequestLogs";
import { exportParams } from "./exportLogs";
import { appliedFilterChips } from "./filterChips";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

vi.mock("./hooks/useMetadataValues", () => ({
  default: () => ({ data: { application: [], service: [], tags: [] } }),
}));

// The Logs filter panel's "Category" control: Denied, Blocked by your budget,
// Rate limited by your gateway or Provider error. It writes the API's
// error_category param, so the URL, the list, the volume strip and the export
// (one shared query) all carry it, and a shared link opens with the category
// picked.

const CATEGORIES = [
  ["denied", "Denied"],
  ["budget", "Budget limit"],
  ["rate_limit", "Rate limited by your gateway"],
  ["provider", "Provider error"],
];

const LOGS = "/dashboard/gateway/logs";

// The Logs page's own wiring: URL filters in, Apply writes them back.
const seen = { filters: null };
function LogsFilters() {
  const { filters, setFilters } = useFilters();
  seen.filters = filters;
  return (
    <FilterPanel
      open
      onClose={vi.fn()}
      filters={filters}
      onApply={setFilters}
    />
  );
}

const urlParams = () =>
  Object.fromEntries(new URLSearchParams(window.location.search));

// The Category control: a labelled select, or a picker under its heading.
const categoryControl = () =>
  screen.queryByLabelText(/^Category$/) ||
  within(screen.getByText(/^Category$/).parentElement).getByRole("combobox");

const openCategory = async (user) => {
  await user.click(categoryControl());
  return screen.getAllByRole("option").map((o) => o.textContent.trim());
};

describe("a link with a category", () => {
  it.each(["denied", "budget", "rate_limit", "provider", "denied,budget"])(
    "opens with error_category=%s applied: the field, a chip or quick filter, the request",
    (category) => {
      renderWithRouter(<LogsFilters />, {
        route: `${LOGS}?error_category=${category}&model=gpt-4o`,
      });
      expect(categoryControl()).not.toHaveTextContent("Any");
      // Denied alone is the page's own quick filter, and needs no start time.
      const alone = category === "denied";
      expect(seen.filters).toEqual({
        errorCategory: category,
        model: "gpt-4o",
        ...(!alone && { startedAfter: expect.any(String) }),
      });
      expect(appliedFilterChips(seen.filters).map((c) => c.key)).toEqual(
        alone ? ["model"] : ["errorCategory", "model", "startedAfter"],
      );
      const params = requestLogQueryParams(seen.filters);
      expect(params.error_category).toBe(category);
      expect(Boolean(params.started_after)).toBe(!alone);
    },
  );
});

describe("the filter panel's Category control", () => {
  it("offers the four categories in words", async () => {
    const user = userEvent.setup();
    renderWithRouter(<LogsFilters />, { route: LOGS });
    const options = await openCategory(user);
    CATEGORIES.forEach(([, label]) => {
      expect(options).toContain(label);
    });
    expect(options).not.toContain("budget");
    expect(options).not.toContain("rate_limit");
  });

  it.each(CATEGORIES)(
    "picking %s writes error_category to the URL, the list and the export",
    async (category, label) => {
      const user = userEvent.setup();
      renderWithRouter(<LogsFilters />, { route: LOGS });
      await openCategory(user);
      await user.click(screen.getByRole("option", { name: label }));
      await user.click(screen.getByRole("button", { name: "Apply" }));
      expect(urlParams().error_category).toBe(category);
      expect(requestLogQueryParams(seen.filters).error_category).toBe(category);
      expect(exportParams(seen.filters).error_category).toBe(category);
    },
  );

  it("keeps the category and the other filters through an unrelated edit", async () => {
    const user = userEvent.setup();
    renderWithRouter(<LogsFilters />, {
      route: `${LOGS}?error_category=rate_limit&model=gpt-4o`,
    });
    expect(categoryControl()).toHaveTextContent("Rate limited by your gateway");
    await user.type(screen.getByPlaceholderText("e.g., user_123"), "user-1");
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(urlParams()).toEqual({
      error_category: "rate_limit",
      model: "gpt-4o",
      user_id: "user-1",
      // The start time the category needs, shown in the panel and applied.
      started_after: expect.any(String),
    });
    expect(requestLogQueryParams(seen.filters)).toEqual(
      expect.objectContaining({ error_category: "rate_limit" }),
    );
  });

  it("clears the category with Clear all", async () => {
    const user = userEvent.setup();
    renderWithRouter(<LogsFilters />, {
      route: `${LOGS}?error_category=budget`,
    });
    expect(categoryControl()).toHaveTextContent("Budget limit");
    await user.click(screen.getByRole("button", { name: "Clear all" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(urlParams().error_category).toBeUndefined();
    expect(requestLogQueryParams(seen.filters).error_category).toBeUndefined();
  });
});

describe("an applied category's chip", () => {
  it.each(CATEGORIES.filter(([category]) => category !== "denied"))(
    "names %s in words",
    (category, label) => {
      renderWithRouter(<LogsFilters />, {
        route: `${LOGS}?error_category=${category}`,
      });
      const labels = appliedFilterChips(seen.filters).map((c) => c.label);
      expect(labels.some((l) => l.includes(label))).toBe(true);
      expect(labels.join(" ")).not.toContain("error_category");
    },
  );

  it("keeps the logs behind readable with a transparent backdrop", () => {
    renderWithRouter(<LogsFilters />, { route: LOGS });
    expect(
      document.querySelector(".MuiBackdrop-root").style.backgroundColor,
    ).toBe("transparent");
  });

  it("keeps the multi-value pickers at the 28px field height", () => {
    renderWithRouter(<LogsFilters />, { route: LOGS });
    expect(
      document.querySelector(
        ".MuiDrawer-paper .MuiAutocomplete-inputRoot.MuiInputBase-sizeSmall",
      ),
    ).not.toBeNull();
    // Without the drawer rule a small multi-value picker pads to 36px. jsdom
    // doesn't rank rules by specificity, so check the rule itself is on the page.
    const css = [...document.querySelectorAll("style")]
      .map((tag) => tag.textContent)
      .join("");
    expect(css).toMatch(
      /\.MuiAutocomplete-root \.MuiAutocomplete-inputRoot\.MuiInputBase-sizeSmall\{padding-top:2px;padding-bottom:2px;\}/,
    );
  });
});
