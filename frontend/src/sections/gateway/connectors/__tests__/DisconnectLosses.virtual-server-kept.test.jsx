import React from "react";
import { virtualServerFate } from "../hooks/useVirtualServerFate";
import { expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import DisconnectLosses from "../components/DisconnectLosses";
import { orgRemovalScope } from "../components/disconnect-losses";

let config;
vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => config,
  }),
);

function slateApp() {
  return {
    id: "slate",
    name: "Slate Mail",
    providers: [{ id: "key", credential: { kind: "api_key", mode: "shared" } }],
    servers: [
      {
        server_id: "slate",
        provider: "key",
        credential_mode: "shared",
        virtual_server: { slug: "slate" },
      },
    ],
  };
}

it("lists resolved affected bundles with loses-tools and left-empty impact", () => {
  config = {
    data: {
      mcp: {
        virtual_servers: {
          slate: { members: ["slate"] },
          "team-ops": { title: "Team Ops", members: ["slate", "other"] },
        },
      },
    },
  };
  const app = slateApp();
  render(
    <DisconnectLosses
      open
      app={app}
      action={orgRemovalScope(app)}
      onClose={vi.fn()}
      onConfirm={vi.fn()}
    />,
  );
  const review = screen.getByRole("dialog");
  expect(review).toHaveTextContent("Affected virtual server bundles");
  expect(review).toHaveTextContent(
    "slate — left empty (and its tool rules will be removed)",
  );
  expect(review).toHaveTextContent("Team Ops — loses this app’s tools");
  expect(review).toHaveTextContent(
    "This does not directly edit other apps’ saved tool rules.",
  );
});

it.each([
  ["pending", { isFetching: true }],
  ["failed", { isError: true }],
])(
  "falls back to unknown bundle impact when config is %s",
  (_, current) => {
    config = current;
    const app = slateApp();
    render(
      <DisconnectLosses
        open
        app={app}
        action={orgRemovalScope(app)}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );
    const review = screen.getByRole("dialog");
    expect(review).toHaveTextContent(
      "slate — impact could not be confirmed",
    );
    expect(review).toHaveTextContent(
      "Virtual servers may lose this app’s tools. A virtual server and its rules may be removed if it belongs to an affected server and no members remain.",
    );
  },
);

it("does not promote a cached virtual server report while a current read is pending", () => {
  const server = { server_id: "slate", virtual_server: { slug: "slate" } };
  const pendingConfig = {
    isFetching: true,
    data: {
      mcp: { virtual_servers: { slate: { members: ["slate", "other"] } } },
    },
  };
  expect(
    virtualServerFate({}, server, pendingConfig, { requireCurrent: true }),
  ).toBe("unknown");
});
