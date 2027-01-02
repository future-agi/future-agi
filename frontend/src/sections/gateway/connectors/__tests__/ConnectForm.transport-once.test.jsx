import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "@testing-library/react";

import userEvent from "@testing-library/user-event";

import { renderMcp } from "../../mcp/testing/renderMcp";
import ConnectForm from "../components/ConnectForm";

// The picker describes ownership; transport is shown once in Key details.
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../hooks/useConnectorCatalog", () => ({
  useRefreshConnectorState: () => vi.fn(),
  useAddConnector: () => ({ add: vi.fn(), isPending: false }),
  useStoreConnectorKey: () => ({ store: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useMyConnections", () => ({
  useStartConnect: () => ({ start: vi.fn(), pending: null }),
}));

afterEach(cleanup);

const pat = {
  id: "pat",
  credential: {
    mode: "shared",
    kind: "bearer",
    label: "Personal access token",
  },
};
const signIn = {
  id: "mcp",
  credential: { mode: "per_user", kind: "oauth", label: "OAuth account" },
};
const airtable = { id: "airtable", name: "Airtable", default_provider: "pat" };

function show(providers, app = airtable, provider = pat) {
  renderMcp(
    <ConnectForm
      gatewayId="gw-1"
      app={app}
      provider={provider}
      providers={providers}
      onProvider={() => {}}
      mcp={{ state: "on" }}
    />,
  );
}

describe("the key form says how the key is sent", () => {
  it.each([true, false])(
    "keeps transport in Key details only when a choice is %s",
    async (multiple) => {
      show(multiple ? [signIn, pat] : [pat]);
      if (multiple)
        expect(
          screen.getByRole("radio", {
            name: "API key · One shared key for the organization",
          }),
        ).toBeChecked();
      const details = screen.getByText("Key details");
      await userEvent.click(details);
      expect(
        within(details.parentElement).getAllByText(/Sent as a bearer token/),
      ).toHaveLength(1);
      expect(screen.getAllByText(/Sent as a bearer token/)).toHaveLength(1);
    },
  );

  it("takes Exa transport out of the help sentence without losing the plan and limits", async () => {
    const provider = {
      id: "api-key",
      credential: {
        kind: "api_key",
        mode: "shared",
        in: "header",
        name: "x-api-key",
        help: "An Exa API key, sent in the x-api-key header. Calls use your Exa team's plan and limits.",
      },
    };
    show([provider], { id: "exa", name: "Exa" }, provider);
    expect(
      screen.getByText("Calls use your Exa team's plan and limits."),
    ).toBeVisible();
    await userEvent.click(screen.getByText("Key details"));
    expect(screen.getAllByText(/x-api-key header/i)).toHaveLength(1);
  });
});
