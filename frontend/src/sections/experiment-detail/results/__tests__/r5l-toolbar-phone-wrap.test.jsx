import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import Main from "src/layouts/dashboard/main";
import RunResultsView from "../RunResultsView";

const fixture = vi.hoisted(() => {
  const runs = [
    { run_id: "baseline", label: "#1A", status: "Completed" },
    { run_id: "candidate", label: "#2A", status: "Completed" },
  ];
  return {
    runIds: runs.map((run) => run.run_id),
    data: { rows: [], total: 0, summary: { runs, metrics: [] } },
  };
});
vi.mock("src/api/develop/run-results", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunResults: () => ({ data: fixture.data }),
}));
vi.mock("../ResultDrawer", () => ({ default: () => null }));
vi.mock("../ResultsVerdict", () => ({ default: () => null }));
vi.mock("../EvalBaselineChips", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: {
    get: async () => ({ data: { result: { results: [] } } }),
    post: async () => ({ data: { result: { results: [] } } }),
  },
}));

const client = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});
const theme = createTheme();
const mobile = 390;
const noop = () => {};

function matchesWidth(query, width) {
  return [...query.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
    ([, range, value]) => (range === "min" ? width >= +value : width <= +value),
  );
}

function openCompare() {
  vi.stubGlobal("matchMedia", (query) => ({
    matches: matchesWidth(query, mobile),
    addListener: noop,
    removeListener: noop,
    addEventListener: noop,
    removeEventListener: noop,
  }));
  render(
    <QueryClientProvider client={client}>
      <AuthContext.Provider
        value={{ user: { id: "operator" }, role: "viewer" }}
      >
        <MemoryRouter
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <ThemeProvider theme={theme}>
            <Main>
              <RunResultsView
                mode="compare"
                datasetId="support"
                runIds={fixture.runIds}
                baselineId="baseline"
                onBaselineChange={noop}
              />
            </Main>
          </ThemeProvider>
        </MemoryRouter>
      </AuthContext.Provider>
    </QueryClientProvider>,
  );
  return screen.getByTestId("results-toolbar");
}

// jsdom doesn't apply media queries to the computed style. Check the actual
// Emotion rules emitted for these elements at each breakpoint instead.
function responsiveStyle(el, property, width) {
  let value = "";
  const selectors = new Set([...el.classList].map((cls) => `.${cls}`));
  function visit(rules) {
    for (const rule of rules) {
      if (rule.media && matchesWidth(rule.media.mediaText, width)) {
        visit(rule.cssRules);
      } else if (selectors.has(rule.selectorText)) {
        value = rule.style.getPropertyValue(property) || value;
      }
    }
  }
  for (const sheet of document.styleSheets) visit(sheet.cssRules);
  return value;
}

afterEach(() => {
  cleanup();
  client.clear();
  vi.unstubAllGlobals();
});

it("wraps both toolbar groups on phones without changing the wider layout", () => {
  const row = openCompare();
  const sort = within(row).getByRole("button", { name: /worse first/i });
  const more = within(row).getByRole("button", { name: "More actions" });
  expect(sort).toBeVisible();
  expect(more).toBeVisible();
  for (const group of [row, row.firstElementChild]) {
    for (const width of [360, 390]) {
      expect(responsiveStyle(group, "flex-wrap", width)).toBe("wrap");
    }
    for (const width of [600, 768, 1440]) {
      expect(responsiveStyle(group, "flex-wrap", width)).toBe("nowrap");
    }
  }
});

it("lets the search group shrink and gives the final focus target room on a new line", () => {
  const row = openCompare();
  const more = within(row).getByRole("button", { name: "More actions" });
  const actions = more.closest('[data-action-bar="results"]');
  expect(responsiveStyle(row.firstElementChild, "min-width", mobile)).toBe("0");
  expect(
    responsiveStyle(row.firstElementChild, "flex-shrink", mobile),
  ).not.toBe("0");
  // A zero flex basis would let the clipped More button stay on a line with
  // no room, even when the outer row can wrap. Do not let focus reveal it by
  // scrolling the page; give the action group space in the layout itself.
  expect(responsiveStyle(actions, "flex-basis", mobile)).toBe("100%");
  expect(responsiveStyle(actions, "flex-basis", 600)).toBe("");
});
