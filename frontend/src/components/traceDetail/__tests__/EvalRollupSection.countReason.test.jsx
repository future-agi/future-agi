import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

import EvalRollupSection from "../EvalRollupSection";
import EvalRollupBreakdown from "../EvalRollupSection/EvalRollupBreakdown";

const span = (id, value, extra = {}) => ({
  span_id: id,
  span_name: `${id}-step`,
  value,
  status: "completed",
  ...extra,
});

const rollupOf = (scope, aggregate, spans) => ({
  scope,
  evals: [
    {
      eval_config_id: "cfg",
      eval_name: "obs-judge",
      target_type: "span",
      aggregate,
      spans,
    },
  ],
});

const reasonId = "eval-count-reason";
const reason = () => screen.getByTestId(reasonId);

const failed = rollupOf("span", { pass: 0, fail: 1 }, [
  span("obs-child", "fail", { explanation: "The last reply was incomplete." }),
]);

describe("the breakdown disclosure", () => {
  it("opens and closes the explanation for a span's count", async () => {
    render(<EvalRollupBreakdown rollup={failed} />);

    const show = screen.getByRole("button", {
      name: "Show how 0 of 1 passed is counted",
    });
    expect(show).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId(reasonId)).not.toBeInTheDocument();
    fireEvent.click(show);

    const hide = screen.getByRole("button", {
      name: "Hide how 0 of 1 passed is counted",
    });
    expect(hide).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("eval-rollup-caption")).toHaveTextContent(
      "Counts the latest completed result of each eval. Earlier runs are not counted.",
    );
    expect(reason()).toHaveTextContent(
      "0 of 1 evaluated span passed: “obs-judge” failed on “obs-child-step”.",
    );
    // The explanation supplements the chip, row verdict and judge's own words.
    expect(screen.getByText("0 of 1 passed", { exact: true })).toBeVisible();
    expect(screen.getByText("Fail", { exact: true })).toBeVisible();
    expect(screen.getAllByText("obs-judge", { exact: true })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Show explanation" }));
    expect(screen.getByText("The last reply was incomplete.")).toBeVisible();

    fireEvent.click(hide);
    expect(show).toHaveAttribute("aria-expanded", "false");
    await waitFor(() =>
      expect(screen.queryByTestId(reasonId)).not.toBeInTheDocument(),
    );
  });

  it("adds the latest pass and fail counts across evals in a span", () => {
    const rollup = {
      ...failed,
      evals: [
        ...failed.evals,
        {
          ...failed.evals[0],
          eval_config_id: "cfg-2",
          eval_name: "Tone",
          aggregate: { pass: 1, fail: 0 },
        },
      ],
    };
    render(<EvalRollupBreakdown rollup={rollup} />);

    expect(
      screen.getByRole("button", { name: "Show how 1 of 2 passed is counted" }),
    ).toBeVisible();
  });

  it.each([0.5, { Yes: 1 }, { pass: 0, fail: 0 }])(
    "does not invent a pass count from an aggregate of %j",
    (aggregate) => {
      render(<EvalRollupBreakdown rollup={rollupOf("span", aggregate, [])} />);

      fireEvent.click(
        screen.getByRole("button", {
          name: "Show how the pass count is worked out",
        }),
      );
      expect(
        screen.getByRole("button", {
          name: "Hide how the pass count is worked out",
        }),
      ).toBeVisible();
      expect(screen.queryByTestId(reasonId)).not.toBeInTheDocument();
    },
  );

  it("keeps the per-span wording for a trace", () => {
    render(<EvalRollupBreakdown rollup={{ ...failed, scope: "trace" }} />);

    fireEvent.click(
      screen.getByRole("button", {
        name: "Show per-span breakdown · 1 eval on 1 span",
      }),
    );
    expect(
      screen.getByRole("button", { name: "Hide per-span breakdown" }),
    ).toBeVisible();
    expect(screen.getByText("0 of 1 passed", { exact: true })).toBeVisible();
    expect(screen.getByText("Fail", { exact: true })).toBeVisible();
    expect(
      screen.getByRole("textbox", { name: "Search evaluations or spans" }),
    ).toBeVisible();
  });
});

describe("the sentence that explains a breakdown card's count", () => {
  it("counts every evaluated span of a trace and lists where it failed", () => {
    render(
      <EvalRollupSection
        rollup={rollupOf("trace", { pass: 1, fail: 2 }, [
          span("a", "pass"),
          span("b", "fail"),
          span("c", false),
          span("d", "fail", { status: "errored" }),
        ])}
      />,
    );

    expect(reason()).toHaveTextContent(
      "1 of 3 evaluated spans passed: “obs-judge” failed on “b-step” and “c-step”.",
    );
  });

  it("names at most two failing spans and counts the rest", () => {
    render(
      <EvalRollupSection
        rollup={rollupOf("trace", { pass: 0, fail: 4 }, [
          span("a", "fail"),
          span("b", "fail"),
          span("c", "fail"),
          span("d", "fail"),
        ])}
      />,
    );

    expect(reason()).toHaveTextContent(
      "0 of 4 evaluated spans passed: “obs-judge” failed on “a-step”, “b-step” and 2 more.",
    );
  });

  it("just counts when every evaluated span passed", () => {
    render(
      <EvalRollupSection
        rollup={rollupOf("trace", { pass: 2, fail: 0 }, [
          span("a", "pass"),
          span("b", "pass"),
        ])}
      />,
    );

    expect(reason()).toHaveTextContent("2 of 2 evaluated spans passed.");
  });

  it("keeps each quoted name on one line with an ellipsis when too long", () => {
    render(<EvalRollupSection rollup={failed} />);

    const names = reason().querySelectorAll("[data-name]");
    expect(names).toHaveLength(2);
    for (const name of names) {
      expect(name).toHaveStyle({
        whiteSpace: "nowrap",
        textOverflow: "ellipsis",
        overflow: "hidden",
        maxWidth: "100%",
      });
    }
  });
});
