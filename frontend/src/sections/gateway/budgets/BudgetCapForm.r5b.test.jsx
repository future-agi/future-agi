import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import BudgetCapForm from "./BudgetCapForm";

const copyText = vi.hoisted(() => vi.fn());
vi.mock("../models/copyText", () => ({ copyText }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const TARGET = {
  id: "agents:budget-id-9f3a",
  mode: "config",
  title: "Agent daily cap",
  limit: 5,
  period: "daily",
  notice: "Only the limit changes.",
};

beforeEach(() => copyText.mockClear());

describe("R5b budget cap form: the budget id sits behind Copy reference (A6)", () => {
  it("copies the id from a named action and never shows it", async () => {
    const { container } = render(
      <BudgetCapForm
        target={TARGET}
        mutation={{ mutate: vi.fn(), isPending: false }}
        onReload={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(container.textContent).not.toMatch(/budget-id-9f3a/);
    // Raising a daily cap does not turn daily caps on, and the form says so.
    expect(
      screen.getByText(/this form does not activate admission caps/),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", {
        name: "Copy reference for Agent daily cap",
      }),
    );
    expect(copyText).toHaveBeenCalledWith(
      "agents:budget-id-9f3a",
      "Reference copied",
    );
  });
});
