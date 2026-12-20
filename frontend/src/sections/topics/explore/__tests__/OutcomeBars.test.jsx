import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import OutcomeBar, { OutcomeLegend } from "../OutcomeBars";
import { Results } from "../TopicViews";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => false,
}));

const theme = createTheme({ palette: palette("light"), typography });
// The outcome words on a project that counts runs.
const RUNS = {
  resolved: "Completed",
  partial: "Partly",
  escalated: "Returned",
  unresolved: "Failed",
  unclear: "Unclear",
};
const topic = {
  id: "t1",
  name: "Fix CI",
  lens: "want",
  sessions: 100,
  measure: { value: 0.5, previous: 0.5, delta: 0 },
  outcomes: {
    resolved: 50,
    partial: 0,
    escalated: 20,
    unresolved: 30,
    unclear: 0,
  },
  chips: [],
  daily: [],
  sparkline: [],
  facts: { cost: {} },
  cells: [],
};
const mount = (element) =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter>{element}</MemoryRouter>
    </ThemeProvider>,
  );

describe("outcome bars", () => {
  it("names the outcomes in the words it is given", () => {
    mount(<OutcomeBar topic={topic} max={100} labels={RUNS} />);
    expect(screen.getByRole("img")).toHaveAccessibleName(
      "Completed 50%, Returned 20%, Failed 30%",
    );
  });

  it("reads the topic's own words when it is given none", () => {
    mount(<OutcomeBar topic={{ ...topic, outcomeLabels: RUNS }} max={100} />);
    expect(screen.getByRole("img")).toHaveAccessibleName(
      "Completed 50%, Returned 20%, Failed 30%",
    );
  });

  it("keeps its own words when there are none", () => {
    mount(<OutcomeBar topic={topic} max={100} />);
    expect(screen.getByRole("img")).toHaveAccessibleName(
      "Resolved 50%, Escalated 20%, Unresolved 30%",
    );
  });

  it("keeps the table's small bar to each outcome's share", () => {
    mount(<OutcomeBar topic={topic} max={200} dense />);
    const bar = screen.getByRole("img");
    // Half the widest topic, clipped so it never covers the next column.
    expect(bar).toHaveStyle({ width: "50%", overflow: "hidden" });
    const parts = [...bar.children];
    expect(parts).toHaveLength(3);
    // A 1px floor, never the whole bar's width (a bare 1 reads as 100%).
    parts.forEach((part) => expect(part).toHaveStyle({ minWidth: "1px" }));
  });

  it("names the key's colours in the project's words", () => {
    mount(<OutcomeLegend topics={[topic]} live labels={RUNS} />);
    expect(screen.getByText("Completed")).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.queryByText("Resolved")).toBeNull();
  });
});

describe("the topics table's columns", () => {
  const table = (model) =>
    mount(
      <Results
        topics={[topic]}
        model={{
          measure: {
            id: "resolution_rate",
            label: "Task completed",
            unit: "pct",
            higher_is_better: true,
          },
          splits: [],
          source: "live",
          ...model,
        }}
        view="table"
        lens={{ id: "want", name: "What users want" }}
        topicPath={(t) => `/topics/${t.id}`}
        onOpen={vi.fn()}
        handoffs={{
          live: true,
          busy: false,
          whyOn: false,
          explain: vi.fn(),
          check: vi.fn(),
        }}
      />,
    );

  // The design's table has no outcome columns: each row's small bar reads
  // its outcomes, in the project's words.
  it("names its columns as the design does, in the project's words", () => {
    table({ unit_label: { one: "run", many: "runs" }, outcome_labels: RUNS });
    const columns = ["Runs", "Share", "Task completed", "Change", "Users"];
    for (const name of [...columns, "Avg cost", "Trend"])
      expect(screen.getByRole("columnheader", { name })).toBeInTheDocument();
    expect(screen.getByRole("img")).toHaveAccessibleName(
      "Completed 50%, Returned 20%, Failed 30%",
    );
  });

  it("keeps its own words when the server sends none", () => {
    table({});
    expect(
      screen.getByRole("columnheader", { name: "Sessions" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("img")).toHaveAccessibleName(
      "Resolved 50%, Escalated 20%, Unresolved 30%",
    );
  });
});
