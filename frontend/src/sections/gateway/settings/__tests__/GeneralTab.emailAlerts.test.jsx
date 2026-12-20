// Settings > General carries the email alerts card. The gateway still sends
// email alerts, so an existing alert must stay listable, switchable and
// deletable from here.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import GeneralTab from "../GeneralTab";

vi.mock("../../shell/page-status", () => ({
  isGatewayControlHidden: () => true,
}));

vi.mock("../EmailAlertsCard", () => ({
  default: () => <div data-testid="email-alerts-card">Email alerts</div>,
}));

describe("Settings > General: email alerts", () => {
  it("shows the email alerts card", async () => {
    render(
      <GeneralTab
        gateway={{
          name: "default",
          baseUrl: "https://gateway.example.com/v1",
          status: "healthy",
        }}
        config={{}}
        health={null}
        hosted={false}
        deploymentModeConfirmed
      />,
    );
    expect(await screen.findByTestId("email-alerts-card")).toBeInTheDocument();
  });
});
