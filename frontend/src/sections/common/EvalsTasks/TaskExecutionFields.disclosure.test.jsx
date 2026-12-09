import React from "react";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import TaskExecutionFields from "./TaskExecutionFields";

// The upstream pickers read tasks once the block is open.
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

const DISCLOSURE = /Run condition/;

describe("the Run only when block", () => {
  it("is collapsed behind a disclosure until the person opens it", async () => {
    const user = userEvent.setup();
    render(<Form />);
    const toggle = screen.getByRole("button", { name: DISCLOSURE });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByLabelText("Task")).not.toBeVisible();

    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByLabelText("Task")).toBeVisible();
  });

  it("opens by itself when the task already has a condition", () => {
    render(
      <Form
        defaults={{
          run_condition: { task_id: "up", eval_config_id: "", operator: "" },
        }}
      />,
    );
    expect(screen.getByRole("button", { name: DISCLOSURE })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(screen.getByLabelText("Task")).toBeVisible();
  });

  it("gives every field a placeholder and one plain sentence of help", async () => {
    const user = userEvent.setup();
    render(<Form />);
    await user.click(screen.getByRole("button", { name: DISCLOSURE }));
    for (const label of ["Task", "Evaluation", "Value"]) {
      expect(screen.getByLabelText(label)).toHaveAttribute("placeholder");
      expect(screen.getByLabelText(label).getAttribute("placeholder")).not.toBe(
        "",
      );
    }
    expect(
      screen.getByText(
        "Choose a task, its evaluation, and a condition to decide when this task runs.",
      ),
    ).toBeVisible();
  });

  it("keeps the JSON wording out of the visible hint", async () => {
    const user = userEvent.setup();
    const { container } = render(<Form />);
    await user.click(screen.getByRole("button", { name: DISCLOSURE }));
    expect(container.textContent).not.toMatch(/JSON/);
  });

  it("has top padding so the heading never touches the line above", () => {
    render(<Form />);
    const toggle = screen.getByRole("button", { name: DISCLOSURE });
    const section = toggle.closest("[data-run-only-when]");
    expect(section).not.toBeNull();
    expect(getComputedStyle(section).paddingTop).not.toBe("0px");
  });

  it("shows the weekly spend limit as a text field with a numeric keypad and no spinner", () => {
    render(<Form />);
    const limit = screen.getByLabelText("Weekly spend limit");
    expect(limit).toHaveAttribute("type", "text");
    expect(limit).toHaveAttribute("inputmode", "decimal");
    expect(
      limit.closest(".MuiInputBase-root").querySelector("button"),
    ).toBeNull();
  });
});
