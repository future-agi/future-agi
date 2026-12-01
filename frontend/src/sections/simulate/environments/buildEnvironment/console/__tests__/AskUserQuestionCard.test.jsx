import { expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import AskUserQuestionCard from "../AskUserQuestionCard";

it.each([
  [false, "radio"],
  [true, "checkbox"],
])(
  "submits guided choices using only the keyboard (multiSelect: %s)",
  async (multiSelect, role) => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    render(
      <AskUserQuestionCard
        question={{
          step: 1,
          total: 1,
          prompt: "Which records should we use?",
          optionsOnly: true,
          multiSelect,
          options: [{ label: "Returns" }, { label: "Shipping" }],
        }}
        onSubmit={onSubmit}
      />,
    );
    const first = screen.getByRole(role, { name: "Returns" });
    expect(screen.queryByRole(role, { name: "Other" })).not.toBeInTheDocument();
    await user.tab();
    expect(first).toHaveFocus();
    await user.keyboard("[Space]");
    expect(first).toBeChecked();
    if (multiSelect) {
      await user.tab();
      await user.keyboard("[Space]");
    }
    if (!multiSelect) await user.tab();
    const submit = screen.getByRole("button", { name: "Submit" });
    await user.tab();
    expect(submit).toHaveFocus();
    await user.keyboard("[Enter]");
    expect(onSubmit).toHaveBeenCalledWith(
      multiSelect ? ["Returns", "Shipping"] : ["Returns"],
    );
  },
);

it("selects an option with Enter and keeps one tab stop per row", async () => {
  const user = userEvent.setup();
  render(
    <AskUserQuestionCard
      question={{
        step: 1,
        total: 1,
        prompt: "Choose a policy",
        options: [{ label: "Escalate" }, { label: "Auto-approve" }],
      }}
    />,
  );
  const options = screen.getAllByRole("radio");
  expect(options).toHaveLength(3);
  await user.tab();
  expect(options[0]).toHaveFocus();
  await user.keyboard("[Enter]");
  expect(options[0]).toHaveAttribute("aria-checked", "true");
  await user.tab();
  expect(options[1]).toHaveFocus();
});

it("focuses the Other text box when its row is clicked", async () => {
  const user = userEvent.setup();
  render(
    <AskUserQuestionCard
      question={{
        step: 1,
        total: 1,
        prompt: "Choose a policy",
        options: [{ label: "Escalate" }],
      }}
    />,
  );
  await user.click(screen.getByRole("radio", { name: "Other" }));
  expect(screen.getByRole("textbox", { name: "Other answer" })).toHaveFocus();
});
