import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderMcp } from "../../mcp/testing/renderMcp";
import ConnectForm from "./ConnectForm";

const { add } = vi.hoisted(() => ({ add: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../hooks/useConnectorCatalog", () => ({
  CATALOG_QUERY_KEY: ["gateway-connector-catalog"],
  useRefreshConnectorState: () => vi.fn(),
  useAddConnector: () => ({ add, isPending: false }),
  useStoreConnectorKey: () => ({ store: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useMyConnections", () => ({
  useStartConnect: () => ({ start: vi.fn(), pending: null }),
}));

const app = { id: "higgsfield", name: "Higgsfield AI" };
const provider = {
  id: "futureagi-rest",
  credential: {
    mode: "shared",
    kind: "api_key",
    in: "header",
    name: "Authorization",
    header_name: "Authorization",
    label: "Key ID and Key Secret",
    parts: [
      { name: "key_id", label: "Key ID", secret: true },
      { name: "key_secret", label: "Key Secret", secret: true },
    ],
  },
};

beforeEach(() => {
  add.mockReset();
  add.mockResolvedValue({
    app: "higgsfield",
    provider: "futureagi-rest",
    gateway_synced: true,
    credential: { connected: true },
  });
});
afterEach(cleanup);

function show() {
  return renderMcp(
    <ConnectForm
      gatewayId="gw-1"
      app={app}
      provider={provider}
      providers={[provider]}
      onProvider={() => {}}
      mcp={{ state: "on" }}
    />,
  );
}

describe("a two-part key (Key ID + Key Secret)", () => {
  it("shows one field per part and keeps Connect off until both are filled", async () => {
    const user = userEvent.setup();
    show();
    const id = screen.getByLabelText("Key ID");
    const secret = screen.getByLabelText("Key Secret");
    expect(id).toHaveAttribute("type", "password");
    expect(secret).toHaveAttribute("type", "password");
    const connect = screen.getByRole("button", { name: "Connect" });
    expect(connect).toBeDisabled();
    await user.type(id, "kid_123");
    expect(connect).toBeDisabled();
    await user.type(secret, "ksec_456");
    expect(connect).toBeEnabled();
  });

  it("sends the parts by name as credential.parts, never as one value", async () => {
    const user = userEvent.setup();
    show();
    await user.type(screen.getByLabelText("Key ID"), "kid_123");
    await user.type(screen.getByLabelText("Key Secret"), "ksec_456");
    await user.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() => expect(add).toHaveBeenCalledTimes(1));
    const [appId, body] = add.mock.calls[0];
    expect(appId).toBe("higgsfield");
    expect(body.credential).toEqual({
      parts: { key_id: "kid_123", key_secret: "ksec_456" },
    });
    expect(body.credential.value).toBeUndefined();
  });
});
