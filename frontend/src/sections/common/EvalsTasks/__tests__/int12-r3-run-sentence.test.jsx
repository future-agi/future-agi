// Step 30 (INT12 r3): the run condition sentence broke badly. At 1440 (a
// ~640px form column) Value wrapped to its own full-width row; at 390 the
// words 's and is sat alone on lines between stacked fields; the toggle
// "Run only when another task's result matches…" repeated the sentence's own
// "Only run when"; the Task placeholder was cut off ("Choose a project ...").
import React from "react";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "@testing-library/react";
import { useForm } from "react-hook-form";
import TaskExecutionFields from "../TaskExecutionFields";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(async () => ({ data: { result: { table: [] } } })),
  },
  endpoints: {
    project: {
      getEvalTaskList: () => "/eval-tasks/",
      getEvalTaskDetails: (id) => `/eval-task-details/${id}/`,
    },
  },
}));

// eslint-disable-next-line react/prop-types
function Form({ defaults }) {
  const { control } = useForm({ defaultValues: defaults });
  return <TaskExecutionFields control={control} />;
}

// Any of the old or new toggle titles, so the layout checks below fail on
// their assertions rather than on a missing button.
const TOGGLE = /Run condition|Run only when another task's result matches/;

const pageCss = () =>
  Array.from(document.querySelectorAll("style"))
    .map((tag) => tag.textContent)
    .join("\n");

// The flex basis (px) a rule for `selector` inside the sentence sets, from
// the page's generated CSS.
const basisOf = (css, selector) => {
  const escaped = selector.replace(/\./g, "\\.");
  const match = css.match(
    new RegExp(`>${escaped}\\{[^}]*?flex:\\d+ \\d+ (\\d+)px`),
  );
  return match ? Number(match[1]) : null;
};

const openSentence = async () => {
  const user = userEvent.setup();
  render(<Form />);
  await user.click(screen.getByRole("button", { name: TOGGLE }));
  return screen.getByRole("group", { name: /Only run when/ });
};

describe("Run condition field layout", () => {
  it("titles the toggle Run condition, without repeating Only run when", () => {
    render(<Form />);
    const toggle = screen.getByRole("button", { name: TOGGLE });
    expect(toggle).toHaveTextContent(/^Run condition\s*\(optional\)$/);
    expect(toggle).not.toHaveTextContent(/only when/i);
  });

  it("fits Task, Evaluation, Condition and Value on one line in a 600px column", async () => {
    await openSentence();
    const css = pageCss();
    const task = basisOf(css, ".sentence-field");
    const condition = basisOf(css, ".sentence-field.sentence-condition");
    const value = basisOf(css, ".sentence-field.sentence-value");
    expect(task).not.toBeNull();
    expect(condition).not.toBeNull();
    expect(value).not.toBeNull();
    // Task, Evaluation, Condition, Value with 8px gaps.
    const line = task * 2 + condition + value + 3 * 8;
    expect(line).toBeLessThanOrEqual(600);
  });

  it("uses a short Task placeholder that fits the field", async () => {
    const sentence = await openSentence();
    const task = within(sentence).getByLabelText("Task");
    expect(task).toHaveAttribute("placeholder", "Pick a task");
  });
});
