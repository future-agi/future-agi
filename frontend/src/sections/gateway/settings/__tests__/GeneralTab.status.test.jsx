// Settings > General: the Status chip and the Last health check row agree. The
// gateway list's read says the gateway answered (Reachable); Healthy is said
// only once a health check is on record or was just run.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import GeneralTab from "../GeneralTab";

vi.mock("../../shell/page-status", () => ({
  isGatewayControlHidden: () => true,
}));

const renderTab = ({ gateway = {}, config = {}, health = null } = {}) =>
  render(
    <GeneralTab
      gateway={{
        name: "default",
        baseUrl: "https://gateway.example.com/v1",
        status: "healthy",
        ...gateway,
      }}
      config={config}
      health={health}
      hosted={false}
      deploymentModeConfirmed
    />,
  );
const identity = () => screen.getByTestId("gateway-identity");
const valueOf = (label) =>
  within(identity()).getByText(label, { selector: "dt" }).nextElementSibling;

describe("Settings > General: Status and Last health check", () => {
  it("says Reachable, not Healthy, while no health check is recorded", () => {
    renderTab();
    expect(valueOf("Last health check")).toHaveTextContent("No check recorded");
    const status = valueOf("Status");
    expect(within(status).getByText("Reachable")).toBeInTheDocument();
    expect(status).not.toHaveTextContent("Healthy");
  });

  it("says Healthy once a health check is recorded", () => {
    renderTab({
      config: {
        last_health_check: "2026-10-21T15:04:05+00:00",
        last_health_check_status: "healthy",
      },
    });
    expect(within(valueOf("Status")).getByText("Healthy")).toBeInTheDocument();
  });

  it("says Healthy after a health check run on this page", () => {
    renderTab({
      health: { ok: true, at: new Date(), result: { status: "healthy" } },
    });
    expect(within(valueOf("Status")).getByText("Healthy")).toBeInTheDocument();
  });

  it("keeps Unreachable when the gateway did not answer", () => {
    renderTab({ gateway: { status: "unreachable" } });
    expect(
      within(valueOf("Status")).getByText("Unreachable"),
    ).toBeInTheDocument();
  });
});
