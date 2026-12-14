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

it.each([
  [
    "alone",
    { data: { mcp: { virtual_servers: { slate: { members: ["slate"] } } } } },
  ],
  [
    "shared",
    {
      data: {
        mcp: { virtual_servers: { slate: { members: ["slate", "other"] } } },
      },
    },
  ],
  ["pending", { isFetching: true }],
  ["failed", { isError: true }],
])(
  "keeps virtual-server fate conditional with %s config and no bound removal preview",
  (_, current) => {
    config = current;
    const app = {
      id: "slate",
      name: "Slate Mail",
      providers: [
        { id: "key", credential: { kind: "api_key", mode: "shared" } },
      ],
      servers: [
        {
          server_id: "slate",
          provider: "key",
          credential_mode: "shared",
          virtual_server: { slug: "slate" },
        },
      ],
    };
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
      "Virtual servers may lose this app’s tools. A virtual server and its rules may be removed if it belongs to an affected server and no members remain.",
    );
    expect(review).toHaveTextContent(
      "This does not directly edit other apps’ saved tool rules.",
    );
    expect(review).not.toHaveTextContent(
      /virtual server (stays|will stay|will be removed)|Slate Mail's virtual server/i,
    );
  },
);

it("does not promote a cached virtual server report while a current read is pending", () => {
  const server = { server_id: "slate", virtual_server: { slug: "slate" } };
  const config = {
    isFetching: true,
    data: {
      mcp: { virtual_servers: { slate: { members: ["slate", "other"] } } },
    },
  };
  expect(virtualServerFate({}, server, config, { requireCurrent: true })).toBe(
    "unknown",
  );
});
