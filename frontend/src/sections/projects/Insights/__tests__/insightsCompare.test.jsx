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
