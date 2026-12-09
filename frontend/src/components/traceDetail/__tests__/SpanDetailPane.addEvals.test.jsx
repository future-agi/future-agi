import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";

// The trace drawer, and the trace full page that renders it, hand the Evals
// tab an `Add Evals` that opens the task creator the tracing list's
// `+ Add Evals` opens, scoped to the span in view. A span with no evals yet is
// exactly where a user goes to add one, so the button must be there too.

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

const originalLocation = window.location;
let assign;

beforeEach(() => {
  assign = vi.fn();
  Object.defineProperty(window, "location", {
    configurable: true,
    writable: true,
    value: {
      ...originalLocation,
      pathname: "/dashboard/observe/project-1/trace/trace-1",
      search: "?span_id=span-1",
      assign,
    },
  });
  localStorage.clear();
});

afterEach(() => {
  Object.defineProperty(window, "location", {
    configurable: true,
    writable: true,
    value: originalLocation,
  });
});

const renderEvalsTab = async ({ entry = {}, ...props } = {}) => {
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
        onClose={() => {}}
        {...props}
      />
    </QueryClientProvider>,
  );
  await user.click(screen.getByText("Evals"));
  return user;
};

const openedDraft = () => {
  expect(assign).toHaveBeenCalledTimes(1);
  const url = new URL(assign.mock.calls[0][0], "http://app.test");
  expect(url.pathname).toBe("/dashboard/tasks/create");
  const draftId = url.searchParams.get("draft");
  const stored = JSON.parse(localStorage.getItem(`task-draft-${draftId}`));
  return { url, values: stored.values };
};

describe("trace Evals tab Add Evals", () => {
  it.each([
    ["a child span", false],
    ["the trace root", true],
  ])(
    "offers Add Evals on %s with no evals yet and opens the task creator scoped to it",
    async (_label, isRootSpan) => {
      const user = await renderEvalsTab({ isRootSpan });

      expect(
        screen.getByText("No evaluations for this span or its children"),
      ).toBeInTheDocument();
      const button = screen.getByRole("button", { name: /add evals/i });
      expect(button).toHaveTextContent("Add Evals");
      expect(screen.queryByText(/coming soon/i)).not.toBeInTheDocument();

      await user.click(button);

      const { url, values } = openedDraft();
      expect(url.searchParams.get("project")).toBe("project-1");
      expect(url.searchParams.get("returnTo")).toBe(
        "/dashboard/observe/project-1/trace/trace-1?span_id=span-1",
      );
      expect(values.project).toBe("project-1");
      expect(values.rowType).toBe("spans");
      // One span is the whole scope, so it is always evaluated: a sampled
      // run could skip it and leave this tab with no new result.
      expect(values.samplingRate).toBe(100);
      expect(values.filters).toHaveLength(1);
      expect(values.filters[0]).toMatchObject({
        property: "span_id",
        propertyId: "span_id",
        fieldCategory: "system",
        apiColType: "SYSTEM_METRIC",
        filterConfig: {
          filterType: "text",
          filterOp: "equals",
          filterValue: "span-1",
        },
      });
    },
  );

  it("keeps Add Evals beside the list once the span has evals", async () => {
    const user = await renderEvalsTab({
      entry: {
        eval_scores: [
          {
            eval_config_id: "eval-1",
            eval_name: "Toxicity check",
            output_type: "Pass/Fail",
            result: true,
            score: 100,
          },
        ],
      },
    });

    await user.click(screen.getByRole("button", { name: /add evals/i }));
    const { values } = openedDraft();
    expect(values.filters[0].filterConfig.filterValue).toBe("span-1");
    expect(values.samplingRate).toBe(100);
  });

  it("shows no Add Evals on a read-only trace", async () => {
    await renderEvalsTab({ readOnly: true });

    expect(
      screen.getByText("No evaluations for this span or its children"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /add evals/i }),
    ).not.toBeInTheDocument();
  });
});
