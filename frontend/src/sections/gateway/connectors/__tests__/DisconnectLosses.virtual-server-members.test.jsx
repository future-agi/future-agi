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

function oauthSlateApp() {
  return {
    id: "slate",
    name: "Slate Mail",
    providers: [
      { id: "sign-in", credential: { kind: "oauth", mode: "per_user" } },
    ],
    servers: [
      {
        server_id: "slate",
        provider: "sign-in",
        credential_mode: "per_user",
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
    const app = oauthSlateApp();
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

it("lists every dependent virtual server bundle by member reference, even beyond the app card", () => {
  config = {
    data: {
      mcp: {
        virtual_servers: {
          slate: { members: ["slate@alice", "other@bob"] },
          "support-solo": { title: "Support Solo", members: ["slate@alice"] },
        },
      },
    },
  };
  const app = oauthSlateApp();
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
  expect(review).toHaveTextContent("slate — loses this app’s tools");
  expect(review).toHaveTextContent("Support Solo — left empty");
  expect(review).toHaveTextContent(
    "This does not directly edit other apps’ saved tool rules.",
  );
});

it("marks incomplete member lists as unconfirmed in the bundle preview", () => {
  config = {
    data: { mcp: { virtual_servers: { slate: { members: ["slate", null] } } } },
  };
  const app = oauthSlateApp();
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
  expect(review).toHaveTextContent("slate — impact could not be confirmed");
  expect(review).toHaveTextContent(
    "Virtual servers may lose this app’s tools.",
  );
});

it("does not mistake an incomplete member list for provable losses", () => {
  const server = { server_id: "slate", virtual_server: { slug: "slate" } };
  const incompleteConfig = {
    data: { mcp: { virtual_servers: { slate: { members: ["slate", null] } } } },
  };
  expect(
    virtualServerFate({}, server, incompleteConfig, { requireCurrent: true }),
  ).toBe("unknown");
});
