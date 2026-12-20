/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import EvalPickerDrawer from "../EvalPickerDrawer";

// On a 390px phone the Select Evaluation table's fixed columns (expand, Add,
// Type, Eval Type, Output, Created By) are wider than the drawer, so the
// name column used to get no width at all: only "Add" showed and a long name
// ran under the Type chip. On a phone the table keeps room for the name and
// scrolls sideways, and a long name ends in an ellipsis with the full name in
// its title. From sm up the table is unchanged.

const PHONE = "@media(max-width:599.95px)";
const { LONG_NAME } = vi.hoisted(() => ({
  LONG_NAME: "answer-check-mwxltg6q-phone-with-a-long-name",
}));

vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));

vi.mock("src/sections/evals/hooks/useEvalsList", async (importOriginal) => {
  const actual = await importOriginal();
  const rows = [
    {
      id: "tpl-answer-check",
      name: LONG_NAME,
      template_type: "single",
      eval_type: "llm",
      output_type: "pass_fail",
      created_by_name: "E2E Owner",
      current_version: "V1",
    },
  ];
  return {
    ...actual,
    useEvalsList: () => ({
      data: { items: rows, total: rows.length },
      isError: false,
      isLoading: false,
      isFetching: false,
    }),
  };
});

vi.mock("../EvalPickerConfigFull", () => ({ default: () => null }));

const px = (v) => (v === undefined ? 0 : parseFloat(v));

const renderTaskPicker = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <EvalPickerDrawer
        open
        onClose={vi.fn()}
        source="task"
        sourceId="project-1"
        onEvalAdded={vi.fn()}
      />
    </QueryClientProvider>,
  );

describe("Select Evaluation list on a phone", () => {
  it("keeps room for the evaluation name and scrolls the table sideways", () => {
    renderTaskPicker();
    const table = screen.getByRole("table");
    const rules = rulesOf(table);

    // The fixed columns add up to 478px; the name keeps at least 120px more.
    expect(px(rules[PHONE]?.["min-width"])).toBeGreaterThanOrEqual(478 + 120);
    // Desktop keeps the plain fixed layout with no minimum width.
    expect(rules.base["table-layout"]).toBe("fixed");
    expect(rules.base["min-width"]).toBeUndefined();
    expect(Object.keys(rules).sort()).toEqual(["base", PHONE].sort());
  });

  it("ends a long name in an ellipsis with the full name in its title", () => {
    renderTaskPicker();
    const name = screen.getByText(LONG_NAME);

    expect(name).toHaveAttribute("title", LONG_NAME);
    expect(rulesOf(name)[PHONE]?.["min-width"]).toBe("0");
    expect(rulesOf(name.parentElement)[PHONE]?.["min-width"]).toBe("0");
    expect(rulesOf(name).base["min-width"]).toBeUndefined();
    expect(rulesOf(name.parentElement).base["min-width"]).toBeUndefined();
  });
});
