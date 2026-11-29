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
    await user.tab();
    expect(first).toHaveFocus();
    await user.keyboard("[Space]");
    expect(first).toBeChecked();
    if (multiSelect) {
      await user.tab();
      await user.keyboard("[Space]");
    }
    const submit = screen.getByRole("button", { name: "Submit" });
    await user.tab();
    expect(submit).toHaveFocus();
    await user.keyboard("[Enter]");
    expect(onSubmit).toHaveBeenCalledWith(
      multiSelect ? ["Returns", "Shipping"] : ["Returns"],
    );
  },
);
