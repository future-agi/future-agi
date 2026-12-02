import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import SetBudgetDialog from "./SetBudgetDialog";

const mockMutate = vi.fn();

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useSetBudget: () => ({ mutate: mockMutate, isPending: false }),
}));

describe("SetBudgetDialog", () => {
  beforeEach(() => {
    mockMutate.mockClear();
  });

  it("offers only the levels the per-org gateway config has", async () => {
    const user = userEvent.setup();
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);

    await user.click(screen.getByLabelText(/Budget Level/));

    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Organization", "Hard Limit"]);
  });

  it("saves the picked level with its limit", async () => {
    const user = userEvent.setup();
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(mockMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      level: "org_limit",
      config: { limit: 250, alert_threshold: 80, on_exceed: "warn" },
    });
  });

  it("starts from the org's warn threshold, so saving keeps it", async () => {
    const user = userEvent.setup();
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        warnThreshold={0.9}
      />,
    );

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Hard Limit" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "500");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(mockMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      level: "hard_limit",
      config: { limit: 500, alert_threshold: 90, on_exceed: "warn" },
    });
  });

  it("does not save an alert threshold outside 0-100", async () => {
    const user = userEvent.setup();
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");
    await user.clear(screen.getByLabelText(/Alert Threshold/));
    await user.type(screen.getByLabelText(/Alert Threshold/), "100");

    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(mockMutate).not.toHaveBeenCalled();
  });

  it("saves a decimal alert threshold, as the server accepts it", async () => {
    const user = userEvent.setup();
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");
    await user.clear(screen.getByLabelText(/Alert Threshold/));
    await user.type(screen.getByLabelText(/Alert Threshold/), "85.5");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(mockMutate.mock.calls[0][0].config).toEqual({
      limit: 250,
      alert_threshold: 85.5,
      on_exceed: "warn",
    });
  });

  it("keeps a decimal threshold already set, instead of dropping it", () => {
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        warnThreshold={0.8}
        warnThresholds={[0.8, 0.995]}
      />,
    );

    expect(screen.getByLabelText("Alert Threshold (%)")).toHaveValue(80);
    expect(screen.getByLabelText("Alert Threshold 2 (%)")).toHaveValue(99.5);
  });

  it("says each threshold sends a Budget Warning once per period", () => {
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);

    expect(
      screen.getByText(
        /Alert thresholds apply to all of the organization's budgets.*first reaches each percentage of its limit in a period.*Budget Warning are sent once for that threshold/,
      ),
    ).toBeInTheDocument();
  });

  it("saves a second threshold as a sorted list next to the lowest", async () => {
    const user = userEvent.setup();
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");
    await user.clear(screen.getByLabelText("Alert Threshold (%)"));
    await user.type(screen.getByLabelText("Alert Threshold (%)"), "95");
    await user.click(screen.getByRole("button", { name: /Add threshold/ }));
    await user.type(screen.getByLabelText("Alert Threshold 2 (%)"), "80");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(mockMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      level: "org_limit",
      config: {
        limit: 250,
        alert_threshold: 80,
        alert_thresholds: [80, 95],
        on_exceed: "warn",
      },
    });
  });

  it("starts from the org's warning thresholds", () => {
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        warnThreshold={0.8}
        warnThresholds={[0.95, 0.8]}
      />,
    );

    expect(screen.getByLabelText("Alert Threshold (%)")).toHaveValue(80);
    expect(screen.getByLabelText("Alert Threshold 2 (%)")).toHaveValue(95);
  });

  it("allows at most five thresholds", async () => {
    const user = userEvent.setup();
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);

    const add = screen.getByRole("button", { name: /Add threshold/ });
    await user.click(add);
    await user.click(add);
    await user.click(add);
    await user.click(add);

    expect(screen.getByLabelText("Alert Threshold 5 (%)")).toBeInTheDocument();
    expect(add).toBeDisabled();
  });

  it("does not save a repeated threshold", async () => {
    const user = userEvent.setup();
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");
    await user.click(screen.getByRole("button", { name: /Add threshold/ }));
    await user.type(screen.getByLabelText("Alert Threshold 2 (%)"), "80");

    expect(
      screen.getByText("This threshold is already set"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("does not save a second threshold outside 0-100", async () => {
    const user = userEvent.setup();
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");
    await user.click(screen.getByRole("button", { name: /Add threshold/ }));
    const second = screen.getByLabelText("Alert Threshold 2 (%)");
    const save = screen.getByRole("button", { name: "Save" });

    // Empty, then out-of-range values; 0 and 100 are both outside.
    expect(save).toBeDisabled();
    await user.type(second, "0");
    expect(save).toBeDisabled();
    expect(screen.getByText("Number between 0 and 100")).toBeInTheDocument();
    await user.clear(second);
    await user.type(second, "100");
    expect(save).toBeDisabled();
    await user.clear(second);
    await user.type(second, "-5");
    expect(save).toBeDisabled();
    await user.clear(second);
    await user.type(second, "95");
    expect(save).toBeEnabled();
    expect(mockMutate).not.toHaveBeenCalled();
  });

  it("removes the chosen threshold and keeps the others in place", async () => {
    const user = userEvent.setup();
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        warnThreshold={0.8}
        warnThresholds={[0.8, 0.9, 0.95]}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: "Remove threshold 2" }),
    );

    expect(screen.getByLabelText("Alert Threshold (%)")).toHaveValue(80);
    expect(screen.getByLabelText("Alert Threshold 2 (%)")).toHaveValue(95);
    expect(screen.queryByLabelText("Alert Threshold 3 (%)")).toBeNull();
  });

  it("removes a threshold", async () => {
    const user = userEvent.setup();
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        warnThreshold={0.8}
        warnThresholds={[0.8, 0.95]}
      />,
    );

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");
    const remove = screen.getByRole("button", { name: "Remove threshold 2" });
    await user.click(remove);
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(mockMutate.mock.calls[0][0].config).toEqual({
      limit: 250,
      alert_threshold: 80,
      on_exceed: "warn",
    });
  });

  it("says saving turns budgets on when they are off", () => {
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        budgetsConfig={{ enabled: false }}
      />,
    );

    expect(
      screen.getByText(/Saving this budget turns them on/),
    ).toBeInTheDocument();
  });

  it("says nothing about turning budgets on when they are on", () => {
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        budgetsConfig={{ enabled: true, teams: { eng: { limit: 50 } } }}
      />,
    );

    expect(screen.queryByText(/turns them on/)).not.toBeInTheDocument();
    expect(screen.queryByText(/in gateway Settings first/)).toBeNull();
  });

  it("blocks a save that would turn Settings budgets on", async () => {
    const user = userEvent.setup();
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        budgetsConfig={{ enabled: false, teams: { eng: { limit: 50 } } }}
      />,
    );

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");

    expect(
      screen.getByText(/turn budgets on in gateway Settings first/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("lets the Organization level replace a Settings org limit", async () => {
    const user = userEvent.setup();
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        budgetsConfig={{ enabled: false, org_limit: 300 }}
      />,
    );

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Hard Limit" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("blocks a Warn save that would start a dormant Block budget", async () => {
    const user = userEvent.setup();
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        budgetsConfig={{
          enabled: false,
          org_limit: { limit: 50, on_exceed: "block" },
        }}
      />,
    );

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Hard Limit" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");

    expect(screen.getByText(/would then block requests/)).toBeInTheDocument();
    expect(screen.queryByText(/Saving this budget turns them on/)).toBeNull();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    // Saving it as a Block budget is what the user asks for.
    await user.click(screen.getByLabelText(/When Limit Exceeded/));
    await user.click(screen.getByRole("option", { name: /^Block/ }));
    expect(screen.queryByText(/would then block requests/)).toBeNull();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("lets a Warn save replace the Settings hard limit switch", async () => {
    const user = userEvent.setup();
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        budgetsConfig={{ enabled: false, hard_limit: true }}
      />,
    );

    await user.click(screen.getByLabelText(/Budget Level/));
    await user.click(screen.getByRole("option", { name: "Organization" }));
    await user.type(screen.getByLabelText(/Monthly Limit/), "250");

    expect(screen.queryByText(/would then block requests/)).toBeNull();
    expect(
      screen.getByText(/Saving this budget turns them on/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });
});
