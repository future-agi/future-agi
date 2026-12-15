import { describe, expect, it } from "vitest";

import OmegaNotEnabledPage from "src/sections/omega/shell/OmegaNotEnabledPage";
import ProductGate from "src/sections/omega/shell/ProductGate";
import SandboxesGate from "src/sections/omega/shell/SandboxesNotAdmitted";
import { dashboardRoutes } from "../dashboard";

const OMEGA_ON = { enabled: true, pending: false };
const OMEGA_OFF = { enabled: false, pending: false };

function child(route, path) {
  return route?.children?.find((entry) => entry.path === path);
}

describe("Omega product routes under /dashboard", () => {
  it("registers Studio, Deployments, Sandboxes and Hub behind their product gates", () => {
    const [dashboardRoute] = dashboardRoutes(null, null, { omega: OMEGA_ON });

    expect(child(dashboardRoute, "studio")?.element.type).toBe(ProductGate);
    expect(child(dashboardRoute, "studio/*")?.element.type).toBe(ProductGate);
    expect(child(dashboardRoute, "hub")?.element.type).toBe(ProductGate);

    const deployments = child(dashboardRoute, "deployments");
    expect(deployments?.children.find((r) => r.index)?.element.type).toBe(
      ProductGate,
    );
    const sandboxes = child(dashboardRoute, "sandboxes");
    expect(sandboxes?.children.find((r) => r.index)?.element.type).toBe(
      SandboxesGate,
    );

    expect(child(dashboardRoute, "home")).toBeTruthy();
    expect(child(child(dashboardRoute, "settings"), "sandboxes")).toBeTruthy();
  });

  it("keeps the same paths with the not-enabled page when the Omega switch is off", () => {
    const [dashboardRoute] = dashboardRoutes(null, null, { omega: OMEGA_OFF });

    expect(child(dashboardRoute, "studio")?.element.type).toBe(
      OmegaNotEnabledPage,
    );
    expect(child(dashboardRoute, "hub")?.element.type).toBe(
      OmegaNotEnabledPage,
    );
    // Sign-in never lands on the not-enabled page.
    expect(child(dashboardRoute, "home")).toBeUndefined();
  });
});
