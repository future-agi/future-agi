/* eslint-disable react/prop-types */
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import RlGradingDrawer from "../RlGradingDrawer";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

const bench = {
  id: "env-bench-tau-retail-x1",
  templateId: "env-bench-tau-retail",
  surface: "chat",
};

describe("How grading works on a public benchmark", () => {
  it("shows the benchmark's own grader, not our pass rules", () => {
    render(
      <RlGradingDrawer open onClose={() => {}} env={bench} envState={{}} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "A fail" }));
    expect(screen.getByText(/τ-bench's grader failed it/)).toBeInTheDocument();
    expect(screen.getByText(/from τ-bench's grader/)).toBeInTheDocument();
    expect(screen.getByText("Check")).toBeInTheDocument();
    expect(screen.queryByText("Pass rule")).toBeNull();
    expect(screen.getByText("τ-bench @ 14bf0ef")).toBeInTheDocument();
    expect(
      screen.getByText("The grader's expected answers stay on our side."),
    ).toBeInTheDocument();
  });
});
