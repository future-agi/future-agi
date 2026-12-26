import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp } from "../../mcp/testing/renderMcp";
import AccessControl from "../components/AccessControl";

vi.mock("../../mcp/hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({ virtualServers: true }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// Mirrors the native OAuth provider card: no declared tools and no serialized
// defaultPosture. The manifest's ask posture is not a runtime approval policy.
const provider = {
  id: "mcp",
  account_modes: ["agent", "user"],
  credential: { kind: "oauth", mode: "per_user" },
  connect: { served: true, configure_oauth: true },
  tools: [],
};
const declaredTools = [
  { name: "list_records", gateway_posture: "allow", title: "List records" },
  {
    name: "delete_record",
    gateway_posture: "deny",
    reason: "destructive_tool",
  },
];
const missingList = "The catalog does not list tools for this method.";
const policyGuidance =
  "A missing list does not mean read-only access or that tools are approved.";
const inventedRestriction =
  "Read-only tools are allowed. Tools that change or delete data are blocked.";

describe("R3-H6-003 empty tool declarations", () => {
  it.each([
    ["empty", []],
    ["missing", undefined],
  ])("does not invent restrictions for an %s declaration", (_, tools) => {
    renderMcp(
      <AccessControl appName="Fixture" provider={{ ...provider, tools }} />,
    );

    expect(screen.getByText(missingList)).toBeVisible();
    expect(screen.getByText(policyGuidance)).toBeVisible();
    expect(screen.queryByText(inventedRestriction)).toBeNull();
    expect(screen.queryByText(/Catalog policy:/)).toBeNull();
  });

  it("distinguishes an empty historical listing from the current declaration", () => {
    renderMcp(
      <AccessControl
        appName="Fixture"
        provider={{ ...provider, tools: declaredTools }}
        server={{
          server_id: "fixture",
          virtual_server: { slug: "fixture" },
          tools: [],
        }}
      />,
    );

    expect(
      screen.getByText("No tools were recorded when this app was added."),
    ).toBeVisible();
    expect(screen.queryByText(policyGuidance)).toBeNull();
    expect(screen.queryByText(inventedRestriction)).toBeNull();
    expect(screen.queryByText(missingList)).toBeNull();
    expect(screen.queryByText("list_records")).toBeNull();
  });

  it("preserves explicit allowed and blocked declarations", () => {
    renderMcp(
      <AccessControl
        appName="Fixture"
        provider={{ ...provider, tools: declaredTools }}
      />,
    );

    expect(
      screen.getByText("Catalog policy: 1 allowed without approval, 1 blocked"),
    ).toBeVisible();
    expect(screen.getByText("list_records")).toBeInTheDocument();
    expect(screen.getByText("delete_record")).toBeInTheDocument();
    expect(screen.getByText("Allowed")).toBeInTheDocument();
    expect(screen.getByText("Blocked")).toBeInTheDocument();
    expect(
      screen.getByText("Blocked: it can delete or overwrite data."),
    ).toBeInTheDocument();
    expect(screen.queryByText(policyGuidance)).toBeNull();
  });

  it("keeps a populated historical listing when the declaration is empty", () => {
    renderMcp(
      <AccessControl
        appName="Fixture"
        provider={provider}
        server={{ server_id: "fixture", tools: declaredTools }}
      />,
    );

    expect(
      screen.getByText("Saved rules: 1 allowed without approval, 1 blocked"),
    ).toBeVisible();
    expect(screen.getByText("list_records")).toBeInTheDocument();
    expect(screen.getByText("delete_record")).toBeInTheDocument();
    expect(
      screen.getByText(
        "These are the tools and access rules recorded when this app was added.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(policyGuidance)).toBeNull();
  });

  it("updates the empty-state guidance when the selected provider changes", () => {
    const { rerender } = renderMcp(
      <AccessControl appName="Fixture" provider={provider} />,
    );
    expect(screen.getByText(missingList)).toBeVisible();

    rerender(
      <AccessControl
        appName="Fixture"
        provider={{ ...provider, id: "declared", tools: declaredTools }}
      />,
    );
    expect(
      screen.getByText("Catalog policy: 1 allowed without approval, 1 blocked"),
    ).toBeVisible();
    expect(screen.queryByText(missingList)).toBeNull();
  });
});
