import React from "react";
import { expect, it } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import CustomContractAndCreditsCard from "../CustomContractAndCreditsCard";

const rowOf = (invoice, hasDue = true) => {
  render(
    <CustomContractAndCreditsCard
      customContract={{
        active: true,
        status: "active",
        plan_display_name: "Enterprise Custom",
        recent_invoices: [{ invoice_number: "INV-1", ...invoice }],
      }}
    />,
  );
  if (hasDue) expect(screen.getByRole("columnheader", { name: "Due" })).toBeVisible();
  return within(screen.getByText("INV-1").closest("tr"));
};

it.each([
  ["overdue", "2026-03-09", "Mar 9, 2026", "Overdue"],
  ["sent", "2026-03-09", "Mar 9, 2026", "Sent"],
  ["pending_transfer", "2026-03-09", "Mar 9, 2026", "Pending Transfer"],
  ["sent", "2999-04-01", "Apr 1, 2999", "Sent"],
  ["paid", "2026-03-01", "Mar 1, 2026", "Paid"],
  ["void", "2026-03-01", "Mar 1, 2026", "Void"],
  ["draft", "2026-03-01", "Mar 1, 2026", "Draft"],
])("a %s invoice due on %s", (status, due, dueText, label) => {
  const row = rowOf({ status, due_date: due });

  expect(row.getByText(dueText)).toBeInTheDocument();
  expect(row.getByText(label)).toBeInTheDocument();
});

// Invoices have a Stripe rail by default, also where a marketplace collects them, so
// only the server can tell which one is overdue.
it.each(["stripe_invoice", "aws_marketplace", "gcp_marketplace"])(
  "a sent invoice on the rail %s keeps the status of the server",
  (rail) => {
    const row = rowOf({
      status: "sent",
      due_date: "2026-03-01",
      payment_rail: rail,
    });

    expect(row.getByText("Sent")).toBeVisible();
  },
);

it("an invoice without a due date has a dash there", () => {
  const row = rowOf({ status: "sent", due_date: null }, false);

  expect(row.getAllByRole("cell")[3]).toHaveTextContent("—");
  expect(row.getByText("Sent")).toBeVisible();
});
