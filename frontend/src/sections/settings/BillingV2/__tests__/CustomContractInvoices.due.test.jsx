import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import CustomContractAndCreditsCard from "../CustomContractAndCreditsCard";

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-03-10T12:00:00Z"));
});
afterEach(() => vi.useRealTimers());

const rowOf = (invoice) => {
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
  expect(screen.getByRole("columnheader", { name: "Due" })).toBeVisible();
  return within(screen.getByText("INV-1").closest("tr"));
};

it.each([
  ["sent", "2026-03-09", "Mar 9, 2026", "Overdue"],
  ["pending_transfer", "2026-03-09", "Mar 9, 2026", "Overdue"],
  ["overdue", "2026-03-09", "Mar 9, 2026", "Overdue"],
  ["sent", "2026-03-10", "Mar 10, 2026", "Sent"],
  ["pending_transfer", "2026-04-01", "Apr 1, 2026", "Pending Transfer"],
  ["paid", "2026-03-01", "Mar 1, 2026", "Paid"],
  ["void", "2026-03-01", "Mar 1, 2026", "Void"],
  ["draft", "2026-03-01", "Mar 1, 2026", "Draft"],
])("a %s invoice due on %s", (status, due, dueText, label) => {
  const row = rowOf({ status, due_date: due });

  expect(row.getByText(dueText)).toBeInTheDocument();
  expect(row.getByText(label)).toBeInTheDocument();
});

it.each(["aws_marketplace", "gcp_marketplace"])(
  "an invoice that is not paid to us (%s) is not called overdue",
  (rail) => {
    const row = rowOf({
      status: "sent",
      due_date: "2026-03-01",
      payment_rail: rail,
    });

    expect(row.getByText("Sent")).toBeVisible();
  },
);

it("an invoice without a due date is not called overdue", () => {
  expect(
    rowOf({ status: "sent", due_date: null }).getByText("Sent"),
  ).toBeVisible();
});
