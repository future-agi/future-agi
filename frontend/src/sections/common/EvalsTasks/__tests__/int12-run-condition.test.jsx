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

const DISCLOSURE = /Run condition/;

describe("Only run when: labelled condition fields", () => {
  it("labels the fields Task, Evaluation, Condition and Value", async () => {
    const user = userEvent.setup();
    render(<Form />);
    await user.click(screen.getByRole("button", { name: DISCLOSURE }));

    const sentence = screen.getByRole("group", { name: /Only run when/ });
    expect(within(sentence).getByLabelText("Task")).toBeInTheDocument();
    expect(within(sentence).getByLabelText("Evaluation")).toBeInTheDocument();
    expect(within(sentence).getByLabelText("Condition")).toBeInTheDocument();
    expect(within(sentence).getByLabelText("Value")).toBeInTheDocument();
  });

  it("offers above, below, equal to and a fail as the conditions", async () => {
    const user = userEvent.setup();
    render(<Form />);
    await user.click(screen.getByRole("button", { name: DISCLOSURE }));
    const options = within(screen.getByLabelText("Condition"))
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(options).toEqual(
      expect.arrayContaining(["above", "below", "equal to", "a fail"]),
    );
  });

  it("never shows the word Upstream", async () => {
    const user = userEvent.setup();
    const { container } = render(<Form />);
    await user.click(screen.getByRole("button", { name: DISCLOSURE }));
    expect(container.textContent).not.toMatch(/upstream/i);
    for (const el of container.querySelectorAll("[placeholder],[aria-label]")) {
      expect(el.getAttribute("placeholder") || "").not.toMatch(/upstream/i);
      expect(el.getAttribute("aria-label") || "").not.toMatch(/upstream/i);
    }
  });

  it("stacks the fields at phone width", async () => {
    const user = userEvent.setup();
    render(<Form />);
    await user.click(screen.getByRole("button", { name: DISCLOSURE }));
    const sentence = screen.getByRole("group", { name: /Only run when/ });
    expect(sentence.querySelector("[data-stacks-below]")).toHaveAttribute(
      "data-stacks-below",
      "sm",
    );
  });
});

describe("Weekly spend limit", () => {
  it("shows a $ prefix and a per week suffix", () => {
    render(<Form />);
    const limit = screen.getByRole("textbox", { name: /Weekly spend limit/ });
    const box = limit.closest(".MuiInputBase-root");
    expect(within(box).getByText("$")).toBeInTheDocument();
    expect(within(box).getByText("per week")).toBeInTheDocument();
  });
});
