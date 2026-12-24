import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import PlanEndingNotice from "../PlanEndingNotice";

const PLAN = {
  is_v2_subscription: true,
  pending_cancel: true,
  cancel_at: "2027-11-01T00:00:00+00:00",
};
const notice = () => screen.getByTestId("plan-ending-notice");

describe("PlanEndingNotice", () => {
  it.each([
    ["nothing is loaded yet", undefined],
    ["nothing is cancelled", { ...PLAN, pending_cancel: false }],
  ])("says nothing while %s", (_name, data) => {
    render(<PlanEndingNotice data={data} />);
    expect(screen.queryByTestId("plan-ending-notice")).toBeNull();
  });

  it("names the plan and the day, and leads to the page that undoes it", () => {
    render(<PlanEndingNotice data={PLAN} />);
    expect(notice()).toHaveTextContent(
      "Your plan ends on 2027-11-01. You then move to Developer.",
    );
    expect(notice()).not.toHaveTextContent(/add-on/);
    expect(screen.getByRole("link", { name: "Keep my plan" })).toHaveAttribute(
      "href",
      "/dashboard/settings/pricing",
    );
  });

  it("gives no day when the server knows none", () => {
    render(<PlanEndingNotice data={{ ...PLAN, cancel_at: null }} />);
    expect(notice()).toHaveTextContent(
      "Your plan ends at the end of the paid period.",
    );
  });

  it("does not promise Developer to an older subscription", () => {
    render(<PlanEndingNotice data={{ ...PLAN, is_v2_subscription: false }} />);
    expect(notice()).toHaveTextContent("Your subscription ends on 2027-11-01.");
    expect(notice()).not.toHaveTextContent(/Developer/);
    expect(
      screen.getByRole("link", { name: "See your plan" }),
    ).toBeInTheDocument();
  });
});
