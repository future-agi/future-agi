import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import LatePaymentNotice from "../LatePaymentNotice";

const show = (payment) => render(<LatePaymentNotice payment={payment} />);

describe("LatePaymentNotice", () => {
  it("says that the plan is on", () => {
    show({ paid_for: "Business", amount: "$90.00", is_plan_set: true });

    expect(screen.getByTestId("late-payment-notice")).toHaveTextContent(
      "Your bank payment has arrived. Business is on now, and nothing else was charged for it.",
    );
  });

  it("says where the amount is", () => {
    show({ paid_for: "Business", amount: "$90.00", is_plan_set: false });

    expect(screen.getByTestId("late-payment-notice")).toHaveTextContent(
      "Your bank payment of $90.00 for Business arrived after that change had ended. The amount is a credit on your account and pays your next invoices.",
    );
  });

  it.each([null, undefined])("says nothing without one (%s)", (payment) => {
    show(payment);

    expect(screen.queryByTestId("late-payment-notice")).not.toBeInTheDocument();
  });
});
