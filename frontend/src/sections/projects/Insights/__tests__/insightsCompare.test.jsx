import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import CompareGroups from "../CompareGroups";
import {
  compareGroups,
  compareModel,
  compareText,
  pointsText,
  withCompare,
} from "../insightsCompare";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme({ palette: palette("light"), typography });
const AFTER = ["2026-11-25T00:00:00.000Z", "2026-11-28T00:00:00.000Z"];
const BEFORE = ["2026-11-22T00:00:00.000Z", "2026-11-25T00:00:00.000Z"];
const COMPARE = {
  a: { label: "Prompt v2.4", window: AFTER },
  b: { label: "earlier versions", window: BEFORE },
};
const daily = (before, after) => ({
  "2026-11-22": before[0],
  "2026-11-23": before[1],
  "2026-11-24": before[2],
  "2026-11-25": after[0],
  "2026-11-26": after[1],
  "2026-11-27": after[2],
});
// 30 units before the change and 30 after: "Refund not done" moves from 3
// to 18 of them, "Where is my order" from 15 to 6.
const run = (compare = COMPARE) => ({
  unit: "sessions",
  scope: { label: "Refund status", compare },
  result: {
    totals: { daily: daily([10, 10, 10], [10, 10, 10]) },
    categories: [
      {
        id: "c1",
        name: "Where is my order",
        stats: { daily: daily([5, 5, 5], [2, 2, 2]) },
      },
      {
        id: "c2",
        name: "Refund not done",
        stats: { daily: daily([1, 1, 1], [6, 6, 6]) },
      },
      {
        id: "c3",
        name: "Other",
        stats: { daily: daily([4, 4, 4], [2, 2, 2]) },
      },
      { id: "c4", name: "Empty", stats: { daily: {} } },
    ],
  },
});

describe("a report's two groups", () => {
  it("reads only two groups it can place in time", () => {
    expect(compareGroups(COMPARE)).toEqual(COMPARE);
    expect(compareGroups({ a: COMPARE.a })).toBeNull();
    expect(
      compareGroups({ ...COMPARE, b: { label: "x", window: ["b", "a"] } }),
    ).toBeNull();
    expect(
      compareGroups({ ...COMPARE, a: { label: " ", window: AFTER } }),
    ).toBeNull();
    expect(withCompare({ label: "x" }, null)).toEqual({ label: "x" });
    expect(withCompare({ label: "x" }, COMPARE)).toEqual({
      label: "x",
      compare: COMPARE,
    });
  });

  it("names each group with its days", () => {
    expect(compareText(COMPARE)).toMatch(
      /^Prompt v2\.4 \(Nov 2\d – Nov 2\d\) with earlier versions \(Nov 2\d – Nov 2\d\)$/,
    );
  });

  it("measures each category's share in either group, biggest move first", () => {
    const model = compareModel(run());
    expect(model.a).toMatchObject({ label: "Prompt v2.4", n: 30 });
    expect(model.b).toMatchObject({ label: "earlier versions", n: 30 });
    expect(model.rows.map((row) => row.name)).toEqual([
      "Refund not done",
      "Where is my order",
      "Other",
    ]);
    const [refund] = model.rows;
    expect(refund).toMatchObject({ a: 18, b: 3 });
    expect(pointsText(refund.delta)).toBe("+50 pts");
    expect(pointsText(-0.01)).toBe("−1 pt");
    expect(compareModel({ ...run(), scope: {} })).toBeNull();
  });

  it("says when a group read nothing", () => {
    const empty = run();
    empty.result.totals.daily = daily([0, 0, 0], [10, 10, 10]);
    expect(compareModel(empty).rows).toEqual([]);
  });
});

describe("the report's comparison", () => {
  const mount = (value) =>
    render(
      <ThemeProvider theme={theme}>
        <CompareGroups run={value} unitPlural="sessions" />
      </ThemeProvider>,
    );

  it("tables each category's share in either group", () => {
    mount(run());
    expect(
      screen.getByText("Prompt v2.4 vs earlier versions"),
    ).toBeInTheDocument();
    const table = screen.getByRole("table", {
      name: "Prompt v2.4 vs earlier versions",
    });
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("Refund not done60%10%+50 pts");
    expect(rows[2]).toHaveTextContent("Where is my order20%50%−30 pts");
  });

  it("shows nothing for a report that compares nothing", () => {
    const { container } = mount({ ...run(), scope: {} });
    expect(container).toBeEmptyDOMElement();
  });

  it("says which group read nothing", () => {
    const empty = run();
    empty.result.totals.daily = daily([0, 0, 0], [10, 10, 10]);
    mount(empty);
    expect(
      screen.getByText(
        "This run read no sessions from earlier versions, so the groups can't be compared.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("shows six categories, then all of them", () => {
    const many = run();
    many.result.categories = Array.from({ length: 8 }, (_, i) => ({
      id: `c${i}`,
      name: `Category ${i}`,
      stats: { daily: daily([1, 1, 1], [i, 0, 0]) },
    }));
    mount(many);
    expect(screen.getAllByRole("row")).toHaveLength(7);
    fireEvent.click(screen.getByRole("button", { name: "Show all 8" }));
    expect(screen.getAllByRole("row")).toHaveLength(9);
  });
});

// A report split by the prompt version each session ran: the server drew
// half its sample from each group and its contrast stage wrote what differs
// (ee/agenthub/insights/contrast.py), with sessions of both groups cited.
const SPLIT = {
  a: { label: "Prompt v2.4" },
  b: { label: "earlier versions" },
  split: { lane: "prompt", value: "v24" },
};
const CONTRAST = {
  groups: {
    a: { label: "Prompt v2.4", n: 20 },
    b: { label: "earlier versions", n: 20 },
  },
  split: { lane: "prompt", value: "v24" },
  rows: [
    {
      id: "refund",
      name: "Refund status",
      parent_id: null,
      a: { k: 12, n: 20, value: 0.6 },
      b: { k: 6, n: 20, value: 0.3 },
      delta: 0.3,
    },
    {
      id: "refund-1",
      name: "Refund not done",
      parent_id: "refund",
      a: { k: 10, n: 20, value: 0.5 },
      b: { k: 1, n: 20, value: 0.05 },
      delta: 0.45,
    },
    {
      id: "track",
      name: "Track order",
      parent_id: null,
      a: { k: 8, n: 20, value: 0.4 },
      b: { k: 14, n: 20, value: 0.7 },
      delta: -0.3,
    },
  ],
  differences: [{ id: "unresolved:refund", notable: true }],
  statements: [
    {
      difference_id: "unresolved:refund",
      headline:
        "Refund status: 83% of Prompt v2.4 sessions end unresolved, against 17% in earlier versions",
      detail:
        "In Refund status, 10 of 12 Prompt v2.4 sessions end unresolved, against 1 of 6 in earlier versions.",
      refs_a: ["s0", "s1"],
      refs_b: ["s21"],
    },
  ],
  status: "written",
};
const splitRun = (contrast = CONTRAST) => ({
  unit: "sessions",
  scope: { label: "Refund status", compare: SPLIT },
  result: { categories: [], ...(contrast ? { contrast } : {}) },
});

describe("a report split by version", () => {
  it("reads two groups with no days when a split tells them apart", () => {
    expect(compareGroups(SPLIT)).toEqual(SPLIT);
    expect(compareText(SPLIT)).toBe("Prompt v2.4 with earlier versions");
    expect(withCompare({ label: "x" }, SPLIT)).toEqual({
      label: "x",
      compare: SPLIT,
    });
    // A split by anything but a version or a model is no split.
    expect(
      compareGroups({ ...SPLIT, split: { lane: "tool", value: "x" } }),
    ).toBeNull();
    expect(compareGroups({ ...SPLIT, split: { lane: "prompt" } })).toBeNull();
    // The days the split reads its units over ride along when given.
    const windowed = { ...SPLIT, split: { ...SPLIT.split, window: AFTER } };
    expect(compareGroups(windowed).split).toEqual({
      lane: "prompt",
      value: "v24",
      window: AFTER,
    });
  });

  it("reads the run's contrast: the groups, the top categories and what differs", () => {
    const model = compareModel(splitRun());
    expect(model.a).toEqual({ label: "Prompt v2.4", n: 20 });
    expect(model.b).toEqual({ label: "earlier versions", n: 20 });
    expect(model.rows.map((row) => row.id)).toEqual(["refund", "track"]);
    expect(model.rows[0]).toMatchObject({ a: 12, b: 6, shareA: 0.6 });
    expect(model.statements).toEqual([
      {
        id: "unresolved:refund",
        headline: CONTRAST.statements[0].headline,
        detail: CONTRAST.statements[0].detail,
        refsA: ["s0", "s1"],
        refsB: ["s21"],
      },
    ]);
    // A split run with no contrast yet shows nothing rather than guess.
    expect(compareModel(splitRun(null))).toBeNull();
  });

  it("states no difference that a saved report's own test calls chance", () => {
    const chance = {
      ...CONTRAST,
      differences: [{ id: "unresolved:refund", notable: false }],
    };
    render(
      <ThemeProvider theme={theme}>
        <CompareGroups run={splitRun(chance)} unitPlural="sessions" />
      </ThemeProvider>,
    );
    expect(screen.queryByText(CONTRAST.statements[0].headline)).toBeNull();
    expect(
      screen.getByText(
        "No difference of 5 points or more between the groups is larger than chance.",
      ),
    ).toBeInTheDocument();
    // The shares stay.
    expect(screen.getByRole("table")).toHaveTextContent("Refund status60%30%");
  });

  // 30 of 500 against 10 of 500 is larger than chance, but the run states no
  // gap under 5 points.
  it("does not call a small gap that was left out chance", () => {
    const small = {
      ...CONTRAST,
      groups: {
        a: { label: "Prompt v2.4", n: 500 },
        b: { label: "earlier versions", n: 500 },
      },
      rows: [
        {
          id: "refund",
          name: "Refund status",
          parent_id: null,
          a: { k: 30, n: 500, value: 0.06 },
          b: { k: 10, n: 500, value: 0.02 },
          delta: 0.04,
        },
      ],
      differences: [],
      statements: [],
    };
    render(
      <ThemeProvider theme={theme}>
        <CompareGroups run={splitRun(small)} unitPlural="sessions" />
      </ThemeProvider>,
    );
    expect(screen.getByRole("table")).toHaveTextContent("Refund status6%2%");
    expect(
      screen.queryByText(
        "No difference between the groups is larger than chance.",
      ),
    ).toBeNull();
    expect(
      screen.getByText(/^No difference of 5 points or more/),
    ).toBeInTheDocument();
  });

  it("says what differs with sessions of both groups, then the shares", () => {
    render(
      <ThemeProvider theme={theme}>
        <CompareGroups run={splitRun()} unitPlural="sessions" />
      </ThemeProvider>,
    );
    const list = screen.getByRole("list", { name: "What differs" });
    const [item] = within(list).getAllByRole("listitem");
    expect(item).toHaveTextContent(CONTRAST.statements[0].headline);
    expect(item).toHaveTextContent(CONTRAST.statements[0].detail);
    // Two v2.4 sessions and one earlier one, numbered in turn.
    expect(
      within(item)
        .getAllByRole("button")
        .map((chip) => chip.getAttribute("aria-label")),
    ).toEqual(["Open example 1", "Open example 2", "Open example 3"]);
    expect(within(item).getByText("Prompt v2.4")).toBeInTheDocument();
    expect(within(item).getByText("earlier versions")).toBeInTheDocument();
    const table = screen.getByRole("table", {
      name: "Prompt v2.4 vs earlier versions",
    });
    const rows = within(table).getAllByRole("row");
    expect(rows).toHaveLength(3);
    expect(rows[1]).toHaveTextContent("Refund status60%30%+30 pts");
  });
});
