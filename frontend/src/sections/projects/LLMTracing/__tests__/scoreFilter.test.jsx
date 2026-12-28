import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "src/utils/test-utils";
import {
  hydrateStoredFilterList,
  serializeFilterForApi,
} from "src/api/contracts/filter-contract";
import FilterChips from "../FilterChips";
import ObserveToolbar from "../ObserveToolbar";
import {
  isScoreFilter,
  scoreAnswerText,
  scoreFilterChip,
  scoredLabelId,
  scoredWhenText,
  withScoredColumnsInView,
} from "../scoreFilter";

// A list opened from the Annotation scores page says in one chip which score
// it holds, and editing the other filters leaves it as it is.

const panelProps = vi.hoisted(() => vi.fn());
vi.mock("../TraceFilterPanel", () => ({
  default: (props) => {
    panelProps(props);
    return null;
  },
}));
vi.mock("../DisplayPanel", () => ({ default: () => null }));
vi.mock("../InstantEval/EvaluateMenu", () => ({ default: () => null }));

const number = (op, value) => ({
  filter_type: "number",
  filter_op: op,
  filter_value: value,
});
const local = (...parts) => new Date(...parts).toISOString();
const NOW = new Date(2026, 11, 26, 15, 0);

const scoreFilter = (value, rest) => ({
  column_id: "label-1",
  display_name: "Helpful",
  output_type: "thumbs_up_down",
  filter_config: {
    col_type: "ANNOTATION",
    filter_type: "score",
    filter_op: "equals",
    filter_value: value,
  },
  ...rest,
});
const DOWN = [
  { filter_type: "thumbs", filter_op: "equals", filter_value: "down" },
];

describe("the columns of a list with a score filter", () => {
  const definitions = [
    "trace_name",
    "input",
    "output",
    "status",
    "label-2",
    "label-1",
    "label-1.annotators.asha",
  ].map((field) => ({ field }));
  const fields = (filters, from = definitions) =>
    withScoredColumnsInView(from, scoredLabelId(filters)).map(
      ({ field }) => field,
    );

  it("shows the score one came for right after the output", () => {
    expect(fields([scoreFilter({ answer: DOWN })])).toEqual([
      "trace_name",
      "input",
      "output",
      "label-1",
      "label-1.annotators.asha",
      "status",
      "label-2",
    ]);
  });

  it("leaves every other list as it is", () => {
    const ordinary = { column_id: "label-1", filter_config: {} };
    for (const filters of [undefined, [], [ordinary]])
      expect(fields(filters)).toEqual(definitions.map(({ field }) => field));
    // No output to stand beside.
    const few = [{ field: "trace_name" }, { field: "label-1" }];
    expect(fields([scoreFilter({ answer: DOWN })], few)).toEqual([
      "trace_name",
      "label-1",
    ]);
  });
});

describe("the words of a score filter", () => {
  it.each([
    [DOWN, "thumbs_up_down", "thumbs down"],
    [
      [number("greater_than_or_equal", 0.5), number("less_than", 1.5)],
      "star",
      "1 star",
    ],
    [
      [number("greater_than_or_equal", 3.5), number("less_than", 4.5)],
      "star",
      "4 stars",
    ],
    [
      [number("greater_than_or_equal", 0.3), number("less_than", 0.4)],
      "numeric",
      "0.3 to under 0.4",
    ],
    [
      [number("greater_than_or_equal", 90), number("less_than_or_equal", 100)],
      "numeric",
      "90 to 100",
    ],
    [[number("greater_than", 5)], "numeric", "over 5"],
    [
      [
        {
          filter_type: "categorical",
          filter_op: "equals",
          filter_value: "Yes, partly",
        },
      ],
      "categorical",
      "Yes, partly",
    ],
    [
      [
        {
          filter_type: "text",
          filter_op: "equals",
          filter_value: `Too long, and ${"very ".repeat(20)}dull`,
        },
      ],
      "text",
      "“Too long, and very very very very very very very very very…”",
    ],
    // Any answer of its kind is no word in the chip.
    [[{ filter_type: "text", filter_op: "is_not_null" }], "text", ""],
    [undefined, "star", ""],
  ])("reads the answer %j", (answer, type, words) => {
    expect(scoreAnswerText(answer, type)).toBe(words);
  });

  it("reads the time a score was given", () => {
    const at = (from, to) => scoredWhenText(from, to, NOW);
    // Whole days are named without the hour; the end is not included.
    expect(at(local(2026, 11, 1), local(2026, 11, 8))).toBe("1 Dec to 7 Dec");
    expect(at(local(2026, 11, 3), local(2026, 11, 4))).toBe("on 3 Dec");
    expect(at(local(2026, 10, 26, 14), local(2026, 11, 27))).toBe(
      "26 Nov, 14:00 to 26 Dec",
    );
    expect(at(local(2025, 10, 1), local(2025, 11, 1))).toBe(
      "1 Nov 2025 to 30 Nov 2025",
    );
    expect(at(local(2026, 11, 1), null)).toBe("since 1 Dec");
    expect(at(null, null)).toBe("");
  });

  it("puts the parts of one score in one chip", () => {
    expect(
      scoreFilterChip(
        scoreFilter({
          answer: DOWN,
          scored_from: local(2026, 11, 1),
          scored_to: local(2026, 11, 8),
          score_source: "end_user",
          source_type: "trace",
        }),
        NOW,
      ),
    ).toEqual({
      field: "Helpful",
      op: "",
      value: "thumbs down, given 1 Dec to 7 Dec, by end users",
    });
    // A named person is in the field: that a person gave it goes without
    // saying. A score that names nobody still says how it came in.
    const by = (annotator_id) =>
      scoreFilterChip(
        scoreFilter(
          { answer: DOWN, score_source: "human", annotator_id },
          { display_name: "36 traces with Helpful by Ben Ortiz" },
        ),
        NOW,
      );
    expect(by("ben")).toEqual({
      field: "36 traces with Helpful by Ben Ortiz",
      op: "",
      value: "thumbs down",
    });
    expect(by(null).value).toBe("thumbs down, by people");
    expect(
      scoreFilterChip({
        filter_config: { filter_type: "score", filter_value: {} },
      }),
    ).toEqual({ field: "Annotation score", op: "", value: "any answer" });
  });
});

describe("the chip in the list", () => {
  it("shows words, not the object behind them", () => {
    render(
      <FilterChips
        extraFilters={[scoreFilter({ answer: DOWN, source_type: "trace" })]}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
      />,
    );
    expect(screen.getByText("Helpful")).toBeInTheDocument();
    expect(screen.getByText("thumbs down")).toBeInTheDocument();
    expect(screen.queryByText(/object Object/)).toBeNull();
  });

  it("goes to the server as the link brought it", () => {
    const filter = scoreFilter({
      answer: DOWN,
      source_type: "trace",
      annotator_id: null,
    });
    const [hydrated] = hydrateStoredFilterList([filter]);
    expect(isScoreFilter(hydrated)).toBe(true);
    expect(serializeFilterForApi(hydrated)).toEqual(filter);
  });
});

describe("the filter panel beside it", () => {
  const ordinary = {
    column_id: "model",
    filter_config: {
      col_type: "SYSTEM_METRIC",
      filter_type: "text",
      filter_op: "equals",
      filter_value: "model-a",
    },
  };
  beforeEach(() => panelProps.mockClear());
  afterEach(() => vi.clearAllMocks());

  it("has no row for it, and keeps it when another row changes", () => {
    const apply = vi.fn();
    const score = scoreFilter({ answer: DOWN, source_type: "trace" });
    render(
      <ObserveToolbar
        inline
        tab="trace"
        graphFilters={[score, ordinary]}
        onApplyExtraFilters={apply}
      />,
    );
    const panel = panelProps.mock.calls.at(-1)[0];
    expect(panel.currentFilters.map((row) => row.field)).toEqual(["model"]);
    act(() => panel.onApply(panel.currentFilters));
    expect(apply.mock.calls.at(-1)[0]).toContainEqual(score);
    act(() => panel.onApply([]));
    expect(apply).toHaveBeenLastCalledWith([score]);
  });
});
