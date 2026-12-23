import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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
// picked. This build hides it (shell/page-status.js): only a denied tool call
// is stored with its category (mcp_tool_call_ingestion.py _project_denials),
// and the Denied quick filter lists those.
const hidden = vi.hoisted(() => ({ asShipped: false }));
vi.mock("../shell/page-status", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    isLogFilterHidden: (key, value) =>
      hidden.asShipped && actual.isLogFilterHidden(key, value),
  };
});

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

describe("the Category filter in this build", () => {
  beforeEach(() => {
    hidden.asShipped = true;
  });
  afterEach(() => {
    hidden.asShipped = false;
  });

  it.each(["budget", "rate_limit", "provider", "denied,budget"])(
    "drops error_category=%s from a link: no field, no chip, no request param",
    (category) => {
      renderWithRouter(<LogsFilters />, {
        route: `${LOGS}?error_category=${category}&model=gpt-4o`,
      });
      expect(screen.queryByText(/^Category$/)).toBeNull();
      expect(seen.filters).toEqual({ model: "gpt-4o" });
      expect(appliedFilterChips(seen.filters).map((c) => c.key)).toEqual([
        "model",
      ]);
      expect(requestLogQueryParams(seen.filters)).not.toHaveProperty(
        "error_category",
      );
    },
  );

  it("keeps error_category=denied, which the API applies", () => {
    renderWithRouter(<LogsFilters />, {
      route: `${LOGS}?error_category=denied`,
    });
    expect(requestLogQueryParams(seen.filters).error_category).toBe("denied");
  });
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
});
