import { describe, expect, it } from "vitest";
import { heldNextStep, heldReason } from "../catalog-model";

describe("heldReason and heldNextStep for connectors runtime", () => {
  it.each([
    ["okta", "Okta"],
    ["jira", "Jira"],
    ["confluence", "Confluence"],
  ])(
    "explains missing connectors runtime instead of local-machine setup for %s",
    (id, name) => {
      const appWithCode = {
        id,
        name,
        status: "coming_soon",
        auth_kind: null,
        unavailable_reason: "rest_runtime_not_configured",
        providers: [],
        servers: [],
      };
      const reason = heldReason(appWithCode);
      expect(reason).toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
      expect(reason.toLowerCase()).not.toContain("local setup on your own machine");

      const appCardWithoutCode = {
        id,
        name,
        status: "coming_soon",
        auth_kind: null,
        providers: [],
        servers: [],
      };
      const cardReason = heldReason(appCardWithoutCode);
      expect(cardReason).toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
      expect(cardReason.toLowerCase()).not.toContain("local setup on your own machine");

      const step = heldNextStep(appCardWithoutCode, []);
      expect(step?.text).toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
    },
  );

  it("reads rest_runtime_not_configured from provider reason fields", () => {
    const app = {
      id: "custom-rest-app",
      name: "Custom REST App",
      status: "coming_soon",
      auth_kind: null,
      providers: [{ unavailable_reason: "rest_runtime_not_configured" }],
      servers: [],
    };
    expect(heldReason(app)).toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
    expect(heldReason(app).toLowerCase()).not.toContain("local setup");
  });

  it("preserves local-setup wording only for explicit local/stdio connectors", () => {
    const localApp = {
      id: "local-tool",
      name: "Local Tool",
      status: "coming_soon",
      auth_kind: null,
      local_only: true,
      providers: [],
      servers: [],
    };
    expect(heldReason(localApp)).toContain("local setup on your own machine");
  });
});
