import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import CreateAlertRuleDialog from "./CreateAlertRuleDialog";
import { buildAlertRulePatch } from "./alertRuleUpdates";
import { describeRule } from "./alertingModel";

const mockUpdateMutate = vi.fn();

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useUpdateConfig: () => ({
    mutate: mockUpdateMutate,
    isPending: false,
    isError: false,
    error: null,
  }),
}));
vi.mock("../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [{ name: "billing-prod", gatewayKeyId: "gk-billing" }],
  }),
}));
vi.mock("../logs/hooks/useMetadataValues", () => ({
  default: () => ({ data: { application: [], service: [] } }),
}));

// TH-15429: an alert rule counts only the requests its filters name, so each
// team's rule notifies its own channel.
describe("CreateAlertRuleDialog: filters", () => {
  beforeEach(() => mockUpdateMutate.mockReset());

  it("saves the rule's filter with the new rule", async () => {
    const user = userEvent.setup();
    render(
      <CreateAlertRuleDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        channelNames={["billing-teams"]}
      />,
    );
    await user.type(screen.getByLabelText(/Rule name/), "billing-4xx");
    await user.type(screen.getByLabelText(/Threshold/), "3");
    await user.click(screen.getByRole("button", { name: "Add filters" }));
    await user.click(screen.getByLabelText("API keys"));
    await user.click(screen.getByRole("option", { name: /billing-prod/ }));
    await user.click(
      screen.getByRole("checkbox", { name: "Status class 4xx" }),
    );
    await user.click(screen.getByRole("button", { name: "Create rule" }));

    const [{ config }] = mockUpdateMutate.mock.calls[0];
    expect(config.alerting.rules.at(-1)).toEqual(
      expect.objectContaining({
        name: "billing-4xx",
        // The gateway key id, which the gateway matches on.
        filters: { api_keys: ["gk-billing"], status_classes: ["4xx"] },
      }),
    );
  });

  it("leaves filters off a rule saved without one", async () => {
    const user = userEvent.setup();
    render(<CreateAlertRuleDialog open onClose={vi.fn()} gatewayId="gw-1" />);
    await user.type(screen.getByLabelText(/Rule name/), "all");
    await user.type(screen.getByLabelText(/Threshold/), "1");
    await user.click(screen.getByRole("button", { name: "Create rule" }));
    const [{ config }] = mockUpdateMutate.mock.calls[0];
    expect(config.alerting.rules.at(-1)).not.toHaveProperty("filters");
  });

  it("edits a rule's filter, and clearing it removes the key", async () => {
    const user = userEvent.setup();
    const onSave = vi.fn().mockResolvedValue();
    const rule = {
      name: "checkout",
      metric: "error_count",
      condition: ">=",
      threshold: 1,
      channels: [],
      filters: { metadata: { application: ["checkout"] } },
    };
    render(
      <CreateAlertRuleDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        rule={rule}
        onSave={onSave}
      />,
    );
    await user.click(screen.getByTestId("CancelIcon"));
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(onSave).toHaveBeenCalledWith(rule, { filters: undefined });

    const patch = buildAlertRulePatch({ alerting: { rules: [rule] } }, rule, {
      filters: undefined,
    });
    expect(patch.alerting.rules[0]).not.toHaveProperty("filters");
  });

  it("names a rule's filter where it says when the rule fires", () => {
    const rule = {
      metric: "error_count",
      condition: ">=",
      threshold: 3,
      window: "5m",
      filters: { api_keys: ["gk-billing"], status_classes: ["4xx"] },
    };
    expect(describeRule(rule)).toMatch(
      /over 5m · Keys gk-billing · Status 4xx$/,
    );
    // With the org's keys known, the row names the key.
    const keyLabel = (id) => (id === "gk-billing" ? "billing-prod" : id);
    expect(describeRule(rule, keyLabel)).toMatch(
      /over 5m · Keys billing-prod · Status 4xx$/,
    );
  });
});
