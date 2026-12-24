import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import Breakdown from "../TopicBreakdownCard";
import { toSplitProperty } from "../../api/splitApi";

// One "Which groups" card swaps to another attribute: the picker (the
// Split by picker, stubbed to pick Tool) hands a split property, and the
// card reads that attribute's card from the server (E10b), of its kind.
const h = vi.hoisted(() => ({ read: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../api/topicApi", () => ({
  useTopicConcentration: (...args) => h.read(...args),
}));
vi.mock("../../live/LiveSplit", () => ({
  default: ({ value, onSelect }) => (
    <button
      type="button"
      onClick={() =>
        onSelect({ key: "tool_name", type: "system", label: "Tool" })
      }
    >
      {`Attribute: ${value?.label}`}
    </button>
  ),
}));

const theme = createTheme({ palette: palette("light"), typography });
const scope = {
  project_id: "p1",
  lens: "want",
  measure: "resolution_rate",
  start: "2026-11-18T00:00:00Z",
  end: "2026-12-02T00:00:00Z",
  filters: [],
};
const PROMPT = {
  kind: "measure",
  property: { key: "prompt_version", label: "Prompt version" },
  answer: "v2.4 61% vs 88%",
  worst: { label: "v2.4", value: 0.61, rest: 0.88, sessions: 800 },
  values: [
    { v: "v2.4", label: "v2.4", sessions: 800, value: 0.61, worse: true },
    { v: "v2.3", label: "v2.3", sessions: 400, value: 0.88, worse: false },
    {
      v: "__other__",
      label: "Other",
      sessions: 20,
      value: 0.5,
      is_other: true,
    },
  ],
};
const TOOL = {
  kind: "measure",
  property: { key: "tool_name", label: "Tool" },
  answer: "No clear gap",
  worst: null,
  values: [
    { v: "refund", label: "refund", sessions: 600, value: 0.7, worse: false },
  ],
};

function mount() {
  render(
    <ThemeProvider theme={theme}>
      <Breakdown
        data={{ concentration: [PROMPT], unit_label: { many: "sessions" } }}
        lens="want"
        unit="pct"
        measureLabel="Resolution rate"
        scope={scope}
        projectId="p1"
        topicId="t1"
      />
    </ThemeProvider>,
  );
}

beforeEach(() => {
  h.read.mockImplementation((pid, tid, params) =>
    params.property ? { data: TOOL } : {},
  );
});

describe("Which groups", () => {
  it("draws each value as a bar, the worse one red, Other muted", async () => {
    mount();
    const card = screen.getByRole("group", { name: "Prompt version" });
    expect(within(card).getByTestId("group-answer")).toHaveTextContent(
      "v2.4 61% vs 88%",
    );
    const worse = within(card).getByText("61%").closest("[data-bar]");
    expect(worse).toHaveAttribute("data-bar", "worse");
    const other = within(card).getByText("Other").closest("[data-bar]");
    expect(other).toHaveAttribute("data-bar", "muted");
    // No value opens anything until the list can carry its filter.
    expect(within(card).queryByRole("button", { name: /^v2\.4/ })).toBeNull();
  });

  it("swaps a card to the attribute picked, read from the server", async () => {
    mount();
    fireEvent.click(
      await screen.findByRole("button", { name: "Attribute: Prompt version" }),
    );
    const card = screen.getByRole("group", { name: "Tool" });
    expect(within(card).getByTestId("group-answer")).toHaveTextContent(
      "No clear gap",
    );
    expect(within(card).getByText("refund")).toBeVisible();
    const [pid, tid, params] = h.read.mock.calls.at(-1);
    expect([pid, tid]).toEqual(["p1", "t1"]);
    expect(params).toMatchObject({
      kind: "measure",
      measure: "resolution_rate",
      property: { key: "tool_name", type: "system", label: "Tool" },
    });
    // A split property is what the card's read accepts.
    expect(
      toSplitProperty({ key: "tool_name", type: "system", label: "Tool" }),
    ).toMatchObject({ key: "tool_name", type: "system", value_type: "string" });
  });
});
