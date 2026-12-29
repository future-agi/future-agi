import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import BudgetCapForm from "./BudgetCapForm";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const target = (over) => ({
  id: "keys:budget-id-9f3a",
  title: "Key budget",
  limit: 12.3456,
  period: "monthly",
  notice: "Only the limit changes.",
  ...over,
});

function renderForm(over) {
  return render(
    <BudgetCapForm
      target={target(over)}
      mutation={{ mutate: vi.fn(), isPending: false }}
      onReload={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

describe("raise budget cap dialog reads periods and limits in words", () => {
  it("a budget counted over all time reads All time, as the Budgets page does", () => {
    const { container } = renderForm({ period: "total" });
    expect(container.textContent).toMatch(/Period: All time/);
    expect(container.textContent).not.toMatch(/Period: total/);
  });

  it("any other period starts with a capital letter", () => {
    const { container } = renderForm({ period: "per new run" });
    expect(container.textContent).toMatch(/Period: Per new run/);
  });

  it("the limit hint shows formatted amounts, not raw numbers", () => {
    renderForm();
    const field = screen.getByLabelText("New limit (USD)");
    const hint = document.getElementById(
      field.getAttribute("aria-describedby"),
    );
    expect(hint.textContent).toMatch(/greater than \$12\.3456/);
    expect(hint.textContent).toMatch(/\$1,000,000,000/);
    expect(hint.textContent).not.toMatch(/1000000000/);
    expect(hint.textContent).not.toMatch(/ USD\./);
  });
});

describe("a failed cap save says Try again, never retry", () => {
  it("asks to reload the cap before trying again", () => {
    render(
      <BudgetCapForm
        target={target()}
        mutation={{
          mutate: vi.fn(),
          isPending: false,
          error: new Error("The cap save could not be confirmed."),
        }}
        onReload={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    const alert = screen
      .getAllByRole("alert")
      .find((el) => /could not be confirmed/.test(el.textContent));
    expect(alert.textContent).toMatch(/before trying again/);
    expect(alert.textContent).not.toMatch(/retry/i);
  });
});
