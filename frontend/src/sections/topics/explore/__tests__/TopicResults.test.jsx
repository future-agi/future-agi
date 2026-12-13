import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));
// Row menus are covered elsewhere; a viewer sees none.
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => false,
}));

import { Results } from "../TopicViews";

const theme = createTheme({ palette: palette("light"), typography });
const measure = {
  id: "resolution_rate",
  label: "Resolution rate",
  unit: "pct",
  higher_is_better: true,
};
const lens = { id: "want", name: "What users want" };

const row = (id, name, sessions, value, previous, extra = {}) => {
  const resolved = Math.round(sessions * value);
  return {
    id,
    name,
    lens: "want",
    live: true,
    sessions,
    measure: { value, previous, delta: value - previous },
    outcomes: {
      resolved,
      partial: 0,
      escalated: 0,
      unresolved: sessions - resolved,
    },
    chips: [],
    daily: [],
    sparkline: [
      { date: "2026-11-30", value: 10 },
      { date: "2026-12-01", value: 12 },
    ],
    comparison: "Previous 7 days",
    facts: { cost: {} },
    cells: [],
    ...extra,
  };
};
const topics = [
  row("track", "Track an order", 47900, 0.86, 0.85),
  row("refund", "Refund status", 12500, 0.61, 0.92, { chips: ["got_worse"] }),
  row("cancel", "Cancel subscription", 7200, 0.29, 0.29, { chips: ["new"] }),
  row("address", "Change delivery address", 900, 0.04, 0.05, {
    chips: ["no_tool", "silent_failure", "grew"],
  }),
];

const renderTable = (model, rows = topics) =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter>
        <Results
          topics={rows}
          model={{
            measure,
            splits: [],
            unit_label: { many: "Sessions" },
            ...model,
          }}
          view="bars"
          lens={lens}
          topicPath={(t) => `/topics/${t.id}`}
          onOpen={vi.fn()}
          handoffs={{
            live: true,
            busy: false,
            whyOn: false,
            explain: vi.fn(),
            check: vi.fn(),
          }}
        />
      </MemoryRouter>
    </ThemeProvider>,
  );
const rowOf = (name) =>
  screen.getByRole("link", { name: new RegExp(`^${name}`) });

describe("live topics table", () => {
  it("shows Topic, Sessions, the bar and the measure, with no trend column", () => {
    const { container } = renderTable({ source: "live" });
    expect(
      screen.getByRole("heading", { name: "What users want · 4 topics" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Topic")).toBeInTheDocument();
    expect(screen.getByText("Sessions")).toBeInTheDocument();
    expect(screen.getByText("Resolution rate")).toBeInTheDocument();
    expect(
      container.querySelectorAll('[data-testid="topic-trend"]'),
    ).toHaveLength(0);
    expect(within(rowOf("Track an order")).getByText("47.9k")).toBeVisible();
    expect(within(rowOf("Refund status")).getByText("12.5k")).toBeVisible();
  });

  it("shows a change chip only on a change of 5 points or more", () => {
    renderTable({ source: "live" });
    const refund = rowOf("Refund status");
    expect(within(refund).getByText("↓ 31")).toBeInTheDocument();
    // The chip says it got worse, so the "Got worse" chip is left out.
    expect(within(refund).queryByText("Got worse")).toBeNull();
    // 1 point up, 1 point down, no change: no chip.
    for (const name of [
      "Track an order",
      "Change delivery address",
      "Cancel subscription",
    ])
      expect(within(rowOf(name)).queryByText(/^[↑↓]/)).toBeNull();
  });

  it("keeps full colour only on the row that got worse", () => {
    renderTable({ source: "live" });
    expect(within(rowOf("Refund status")).getByRole("img")).not.toHaveAttribute(
      "data-tone",
    );
    for (const name of [
      "Track an order",
      "Cancel subscription",
      "Change delivery address",
    ])
      expect(within(rowOf(name)).getByRole("img")).toHaveAttribute(
        "data-tone",
        "calm",
      );
  });

  it("names each chip the server sends, two at most", () => {
    renderTable({ source: "live" });
    const address = rowOf("Change delivery address");
    expect(within(address).getByText("No tool")).toBeInTheDocument();
    expect(within(address).getByText("No errors")).toBeInTheDocument();
    expect(within(address).queryByText("Grew")).toBeNull();
    expect(within(rowOf("Cancel subscription")).getByText("New")).toBeVisible();
  });
});

describe("saved report topics table", () => {
  it("keeps its trend column, full counts and every change chip", () => {
    const report = topics.map(({ live: _live, ...t }) => ({
      ...t,
      chips: t.chips.filter((c) => c === "new"),
    }));
    const { container } = renderTable({ source: "report" }, report);
    expect(
      container.querySelectorAll('[data-testid="topic-trend"]'),
    ).toHaveLength(4);
    const track = rowOf("Track an order");
    expect(within(track).getByText("47,900")).toBeInTheDocument();
    expect(within(track).getByText("↑ 1 pp")).toBeInTheDocument();
    expect(within(track).getAllByRole("img")[0]).not.toHaveAttribute(
      "data-tone",
    );
    expect(within(rowOf("Refund status")).getByText("↓ 31 pp")).toBeVisible();
    expect(within(rowOf("Cancel subscription")).getByText("New")).toBeVisible();
  });
});
