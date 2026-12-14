import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp } from "../../mcp/testing/renderMcp";
import AccessControl from "../components/AccessControl";

vi.mock("../../mcp/hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({ virtualServers: true }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// A sign-in app: each person signs in with their own account, so nothing is
// listed when the app is added.
const provider = {
  id: "mcp",
  account_modes: ["user"],
  credential: { kind: "oauth", mode: "per_user" },
  connect: { served: true, configure_oauth: true },
  tools: [],
};

function toolsRow() {
  return screen.getByText("Tools").parentElement;
}

describe("A personal sign-in setup's recorded tools row", () => {
  it("does not present an empty saved setup list as the person's account tools", () => {
    renderMcp(
      <AccessControl
        appName="E2E Echo Sign-in"
        provider={provider}
        server={{
          server_id: "e2e-echo-signin",
          credential_mode: "per_user",
          virtual_server: { slug: "e2e-echo-signin" },
          tools: [],
        }}
      />,
    );

    expect(toolsRow()).toHaveTextContent(
      "No tools were recorded when this app was added.",
    );
    expect(screen.queryByText(/After you sign in/)).toBeNull();
  });
});

describe("A signed-in sign-in app's tools row", () => {
  it.each([
    [true, []],
    [false, []],
    [true, undefined],
    [false, undefined],
  ])(
    "points to the stable own-account heading for Member=%s with saved tools %j",
    (member, tools) => {
      renderMcp(
        <AccessControl
          appName="E2E Echo Sign-in"
          provider={provider}
          member={member}
          canListAccountTools
          server={{
            server_id: "e2e-echo-signin",
            credential_mode: "per_user",
            virtual_server: { slug: "e2e-echo-signin" },
            tools,
          }}
        />,
      );

      expect(toolsRow()).toHaveTextContent(
        "These tools are listed for your own account, not for the whole organization.",
      );
      expect(toolsRow()).toHaveTextContent("Your account's tools");
      expect(toolsRow()).not.toHaveTextContent(
        /View your account|No tools were recorded|Try a tool/,
      );
    },
  );
});
