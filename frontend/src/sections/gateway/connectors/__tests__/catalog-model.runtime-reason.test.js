import { describe, expect, it } from "vitest";
import {
  CONNECTORS_RUNTIME_DOCS_URL,
  heldBadgeLabel,
  heldNextStep,
  heldReason,
} from "../catalog-model";

describe("heldReason and heldNextStep for connectors runtime", () => {
  it.each([
    ["okta", "Okta"],
    ["jira", "Jira"],
    ["confluence", "Confluence"],
  ])(
    "explains missing connectors runtime with role-aware next steps for %s",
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
      expect(reason.toLowerCase()).toContain("connectors runtime");
      expect(reason.toLowerCase()).not.toContain(
        "local setup on your own machine",
      );
      expect(reason).not.toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
      expect(heldBadgeLabel(appWithCode)).toBe("Requires connectors runtime");
      expect(heldBadgeLabel(appWithCode)).not.toMatch(
        /not available in this release/i,
      );

      const appCardWithoutCode = {
        id,
        name,
        status: "coming_soon",
        auth_kind: null,
        providers: [],
        servers: [],
      };
      const cardReason = heldReason(appCardWithoutCode);
      expect(cardReason.toLowerCase()).toContain("connectors runtime");
      expect(cardReason.toLowerCase()).not.toContain(
        "local setup on your own machine",
      );

      // Owner / Admin sees setup step + docs link
      const adminStep = heldNextStep(appWithCode, [], { canManage: true });
      expect(adminStep?.text).toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
      expect(adminStep?.docsUrl).toBe(CONNECTORS_RUNTIME_DOCS_URL);

      // Member is told to ask whoever runs the deployment, without env var leakage
      const memberStep = heldNextStep(appWithCode, [], { canManage: false });
      expect(memberStep?.text.toLowerCase()).toContain(
        "ask whoever runs this deployment",
      );
      expect(memberStep?.text).not.toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
      expect(memberStep?.docsUrl).toBeUndefined();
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
    expect(heldReason(app).toLowerCase()).toContain("connectors runtime");
    expect(heldReason(app)).not.toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
    expect(heldReason(app).toLowerCase()).not.toContain("local setup");
    expect(heldNextStep(app, [], { canManage: true })?.docsUrl).toBe(
      CONNECTORS_RUNTIME_DOCS_URL,
    );
    expect(heldNextStep(app, [], { canManage: false })?.text).not.toContain(
      "AGENTCC_CONNECTORS_RUNTIME_URL",
    );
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
    expect(heldBadgeLabel(localApp)).toBe("Not available in this release");

    const stdioApp = {
      id: "stdio-tool",
      name: "Stdio Tool",
      status: "coming_soon",
      auth_kind: null,
      transport: "stdio",
      providers: [],
      servers: [],
    };
    expect(heldReason(stdioApp)).toContain("local setup on your own machine");
    expect(heldBadgeLabel(stdioApp)).toBe("Not available in this release");
  });
});
