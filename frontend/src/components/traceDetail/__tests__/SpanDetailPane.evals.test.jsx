import React from "react";
import { describe, it, expect, vi } from "vitest";

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  .../** @type {typeof import("src/hooks/useCapabilities")} */ (
    await importOriginal()
  ),
  useFeatureAllowed: () => ({
    allowed: true,
    isLoading: false,
    isError: false,
  }),
}));
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

const failedScore = {
  eval_config_id: "eval-1",
  eval_name: "Toxicity check",
  output_type: "Pass/Fail",
  result: false,
  score: 0,
  explanation: "The reply insults the user.",
};

const rollup = {
  scope: "trace",
  evals: [
    {
      eval_config_id: "eval-1",
      eval_name: "Toxicity check",
      output_type: "Pass/Fail",
      target_type: "span",
      aggregate: { pass: 0, fail: 1 },
      spans: [
        {
          span_id: "span-1",
          span_name: "llm call",
          value: "Failed",
          explanation: "The reply insults the user.",
        },
      ],
    },
  ],
};

const rollupWithTwoSpans = {
  ...rollup,
  evals: [
    {
      ...rollup.evals[0],
      aggregate: { pass: 1, fail: 1 },
      spans: [
        ...rollup.evals[0].spans,
        {
          span_id: "span-2",
          span_name: "tool call",
          value: "Passed",
        },
      ],
    },
  ],
};

const renderEvalsTab = async (entry, onSelectSpan) => {
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={{
          observation_span: {
            id: "span-1",
            trace: "trace-1",
            name: "llm call",
          },
          ...entry,
        }}
        projectId="project-1"
        onSelectSpan={onSelectSpan}
        onClose={() => {}}
      />
    </QueryClientProvider>,
  );
  await user.click(screen.getByText("Evals"));
  return user;
};

describe("SpanDetailPane evals tab", () => {
  it("keeps the eval list, labels, explanation and Fix with AI when a rollup is present", async () => {
    const user = await renderEvalsTab({
      eval_scores: [failedScore],
      eval_rollup: rollup,
    });

    expect(screen.getByPlaceholderText("Search evals...")).toBeInTheDocument();
    // One eval name on the tab: the collapsed rollup adds no second copy.
    expect(screen.getByText("Fail")).toBeInTheDocument();
    await user.click(screen.getByText("Toxicity check"));
    expect(screen.getByText("The reply insults the user.")).toBeVisible();
    // Summary bar and the expanded failed row both offer it.
    expect(screen.getAllByText("Fix with AI").length).toBeGreaterThan(0);
  });

  it("offers the per-span rollup as a collapsed section above the list", async () => {
    const onSelectSpan = vi.fn();
    const user = await renderEvalsTab(
      {
        eval_scores: [failedScore],
        eval_rollup: rollupWithTwoSpans,
      },
      onSelectSpan,
    );

    expect(screen.queryByText("View span")).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: /per-span breakdown/i }),
    );
    // The other span's jump remains available even when the breakdown omits
    // the displayed span's own jump.
    const toolRow = screen.getByText("tool call").parentElement;
    const viewSpan = within(toolRow).getByRole("button", { name: "View span" });
    expect(viewSpan).toBeVisible();
    await user.click(viewSpan);
    expect(onSelectSpan).toHaveBeenCalledWith("span-2");
    expect(screen.getByPlaceholderText("Search evals...")).toBeInTheDocument();
  });

  it("only jumps to other spans in the breakdown when the eval list is empty", async () => {
    const onSelectSpan = vi.fn();
    const user = await renderEvalsTab(
      { eval_rollup: rollupWithTwoSpans },
      onSelectSpan,
    );

    expect(
      screen.getByText("No evaluations for this span or its children"),
    ).toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: /per-span breakdown/i }),
    );

    const currentSpanRow = screen.getByText("Failed", {
      exact: true,
    }).parentElement;
    expect(within(currentSpanRow).getByText("llm call")).toBeVisible();
    expect(
      within(currentSpanRow).queryByRole("button", { name: "View span" }),
    ).not.toBeInTheDocument();
    const otherSpanRow = screen.getByText("tool call").parentElement;
    await user.click(
      within(otherSpanRow).getByRole("button", { name: "View span" }),
    );
    expect(onSelectSpan).toHaveBeenCalledExactlyOnceWith("span-2");
  });

  it("says the rollup is unavailable without hiding the eval list", async () => {
    await renderEvalsTab({
      eval_scores: [failedScore],
      eval_rollup: { scope: "trace", evals: [], error: true },
    });

    expect(
      screen.getByText("Evaluations are temporarily unavailable."),
    ).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search evals...")).toBeInTheDocument();
  });

  it("omits the Action column when all evals belong to the displayed span", async () => {
    await renderEvalsTab({ eval_scores: [failedScore] }, vi.fn());

    expect(screen.getByText("Toxicity check")).toBeVisible();
    expect(screen.queryByRole("button", { name: "View span" })).toBeNull();
    expect(screen.queryByTestId("eval-actions-column")).toBeNull();
  });

  it("keeps View span on the eval on another span and jumps to that span", async () => {
    const onSelectSpan = vi.fn();
    const user = await renderEvalsTab(
      {
        eval_scores: [
          { eval_config_id: "cfg-1", eval_name: "Tone", score: 90 },
        ],
        children: [
          {
            observation_span: { id: "span-2", name: "tool call" },
            eval_scores: [
              { eval_config_id: "cfg-2", eval_name: "Policy", score: 20 },
            ],
          },
        ],
      },
      onSelectSpan,
    );

    expect(screen.getAllByRole("button", { name: "View span" })).toHaveLength(
      1,
    );
    expect(screen.getAllByTestId("eval-actions-column")).toHaveLength(3);
    expect(screen.getByTestId("evals-col-header-span")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "View span" }));
    expect(onSelectSpan).toHaveBeenCalledWith("span-2");
  });
});
