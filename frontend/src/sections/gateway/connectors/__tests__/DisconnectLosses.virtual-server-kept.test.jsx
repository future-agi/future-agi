import React from "react";
import {
  affectedVirtualServerBundles,
  virtualServerFate,
} from "../hooks/useVirtualServerFate";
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

it.each([
  [
    "alone",
    { data: { mcp: { virtual_servers: { slate: { members: ["slate"] } } } } },
    "slate — left empty (and its tool rules will be removed)",
    true,
  ],
  [
    "shared",
    {
      data: {
        mcp: { virtual_servers: { slate: { members: ["slate", "other"] } } },
      },
    },
    "slate — loses this app’s tools",
    true,
  ],
  [
    "pending",
    { isFetching: true },
    "slate — impact could not be confirmed",
    false,
  ],
  [
    "failed",
    { isError: true },
    "slate — impact could not be confirmed",
    false,
  ],
])(
  "reports virtual-server bundle impact accurately with %s config",
  (_, current, expectedBundleLine, resolved) => {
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
    expect(review).toHaveTextContent("Affected virtual server bundles");
    expect(review).toHaveTextContent(expectedBundleLine);
    expect(review).toHaveTextContent(
      "This does not directly edit other apps’ saved tool rules.",
    );
    if (resolved) {
      expect(review).not.toHaveTextContent(
        "Virtual servers may lose this app’s tools.",
      );
    } else {
      expect(review).toHaveTextContent(
        "Virtual servers may lose this app’s tools. A virtual server and its rules may be removed if it belongs to an affected server and no members remain.",
      );
    }
  },
);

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

it("does not overstate left empty when only a subset of an app's servers is removed", () => {
  const multiServerApp = {
    id: "slate",
    name: "Slate Mail",
    providers: [{ id: "key", credential: { kind: "api_key", mode: "shared" } }],
    servers: [
      {
        server_id: "slate-a",
        provider: "key",
        credential_mode: "shared",
        virtual_server: { slug: "slate-a" },
      },
      {
        server_id: "slate-b",
        provider: "key",
        credential_mode: "shared",
        virtual_server: { slug: "slate-b" },
      },
    ],
  };
  config = {
    data: {
      mcp: {
        virtual_servers: {
          "slate-a": { members: ["slate-a"] },
          "slate-b": { members: ["slate-b"] },
          "team-ops": {
            title: "Team Ops",
            members: ["slate-a", "slate-b"],
          },
        },
      },
    },
  };
  expect(
    affectedVirtualServerBundles(multiServerApp, config, {
      serverIds: ["slate-a"],
    }),
  ).toEqual({
    resolved: true,
    pending: false,
    bundles: [
      { id: "slate-a", name: "slate-a", impact: "left_empty", ownServer: true },
      {
        id: "team-ops",
        name: "Team Ops",
        impact: "loses_tools",
        ownServer: false,
      },
    ],
  });
  render(
    <DisconnectLosses
      open
      app={multiServerApp}
      action={{ ...orgRemovalScope(multiServerApp), serverIds: ["slate-a"] }}
      onClose={vi.fn()}
      onConfirm={vi.fn()}
    />,
  );
  const review = screen.getByRole("dialog");
  expect(review).toHaveTextContent(
    "slate-a — left empty (and its tool rules will be removed)",
  );
  expect(review).toHaveTextContent("Team Ops — loses this app’s tools");
  expect(review).not.toHaveTextContent("Team Ops — left empty");
  expect(review).not.toHaveTextContent("slate-b");
});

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
