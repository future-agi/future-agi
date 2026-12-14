import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { renderMcp } from "../../mcp/testing/renderMcp";
import AccessControl from "../components/AccessControl";

vi.mock("../../mcp/hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({ virtualServers: true }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const key = {
  id: "key",
  account_modes: ["agent"],
  credential: { kind: "api_key", mode: "shared" },
  tools: [
    { name: "list_pages", read_only: true, gateway_posture: "allow" },
    {
      name: "edit_page",
      read_only: false,
      gateway_posture: "allow",
      reason: "approval_required",
    },
    {
      name: "perform_operation",
      gateway_posture: "deny",
      reason: "generic_tool",
    },
  ],
};

const server = {
  server_id: "fixture",
  provider: "key",
  credential_mode: "shared",
  tools: [
    { name: "list_pages", access: "allowed" },
    { name: "edit_page", access: "approval_required" },
    { name: "perform_operation", access: "denied" },
  ],
};

describe("overview tool provenance", () => {
  it("distinguishes catalog policy from recorded rules without promising that tools run", () => {
    const { rerender } = renderMcp(
      <AccessControl provider={key} connectionMethod="API key" />,
    );
    expect(
      screen.getByRole("heading", { name: "Tools listed in the catalog" }),
    ).toBeVisible();
    expect(
      screen.getByText(
        "This is the catalog list, not a check of your account.",
      ),
    ).toBeVisible();
    expect(
      screen.getByText(
        /Catalog policy: 1 allowed without approval, 1 needs approval, 1 blocked/,
      ),
    ).toBeVisible();
    expect(screen.getByText("Read")).toBeVisible();
    expect(screen.getByText("Write")).toBeVisible();
    expect(
      screen.getByText(
        "This tool takes a requested operation that the policy can't verify.",
      ),
    ).toBeVisible();

    rerender(
      <AccessControl
        provider={key}
        connectionMethod="API key"
        server={server}
      />,
    );
    expect(
      screen.getByRole("heading", { name: "Tools recorded at setup" }),
    ).toBeVisible();
    expect(
      screen.getByText(
        "These are the tools and access rules recorded when this app was added.",
      ),
    ).toBeVisible();
    expect(
      screen.getByText(
        /Saved rules: 1 allowed without approval, 1 needs approval, 1 blocked/,
      ),
    ).toBeVisible();
    expect(
      within(screen.getByText("edit_page").closest("li")).getByText(
        "Needs approval",
      ),
    ).toBeVisible();
    expect(
      screen.queryByText(/runs without approval|Tools on your connection/i),
    ).toBeNull();
  });

  it("distinguishes an unlisted method, a missing saved list and a recorded empty list", () => {
    const provider = { ...key, tools: [] };
    const { rerender } = renderMcp(
      <AccessControl provider={provider} connectionMethod="API key" />,
    );
    expect(
      screen.getByText("The catalog does not list tools for this method."),
    ).toBeVisible();
    expect(
      screen.getByText(
        "A missing list does not mean read-only access or that tools are approved.",
      ),
    ).toBeVisible();

    rerender(
      <AccessControl
        provider={provider}
        server={{ ...server, tools: undefined }}
      />,
    );
    expect(
      screen.getByText("The tool list has not been checked for this account."),
    ).toBeVisible();
    expect(
      screen.queryByText("No tools were recorded when this app was added."),
    ).toBeNull();

    rerender(
      <AccessControl provider={provider} server={{ ...server, tools: [] }} />,
    );
    expect(
      screen.getByText("No tools were recorded when this app was added."),
    ).toBeVisible();
    expect(
      screen.queryByText(
        "The tool list has not been checked for this account.",
      ),
    ).toBeNull();
    expect(screen.queryByText(/0 tools|allowed without approval/)).toBeNull();
  });
});

describe("saved setups without an offered provider", () => {
  it.each([
    [
      "no recorded tools",
      [],
      "No tools were recorded when this app was added.",
    ],
    [
      "an unread tool list",
      undefined,
      "The tool list has not been checked for this account.",
    ],
  ])("preserves distinct evidence for %s", (_, tools, fact) => {
    renderMcp(
      <AccessControl provider={null} server={{ server_id: "orphan", tools }} />,
    );
    expect(
      screen.getByRole("heading", { name: "Access control" }),
    ).toBeVisible();
    expect(screen.getByText(fact)).toBeVisible();
    expect(
      screen.queryByText(
        /Tools listed in the catalog|allowed without approval|0 tools/,
      ),
    ).toBeNull();
  });

  it("shows the saved rules even when the original provider is no longer offered", () => {
    renderMcp(
      <AccessControl
        provider={null}
        server={{
          server_id: "orphan",
          tools: [{ name: "read_page", gateway_posture: "allow" }],
        }}
      />,
    );
    expect(
      screen.getByRole("heading", { name: "Tools recorded at setup" }),
    ).toBeVisible();
    expect(screen.getByText("read_page")).toBeVisible();
    expect(
      screen.getByText("Saved rules: 1 allowed without approval"),
    ).toBeVisible();
    expect(
      screen.queryByText(/runs without approval|Tools listed in the catalog/),
    ).toBeNull();
  });
});
