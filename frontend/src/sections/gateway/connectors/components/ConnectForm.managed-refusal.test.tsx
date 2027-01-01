import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { renderMcp } from "../../mcp/testing/renderMcp";
import ConnectForm from "./ConnectForm";

const { add } = vi.hoisted(() => ({ add: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../hooks/useConnectorCatalog", () => ({
  useRefreshConnectorState: () => vi.fn(),
  useAddConnector: () => ({ add, isPending: false }),
  useStoreConnectorKey: () => ({ store: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useMyConnections", () => ({
  useStartConnect: () => ({ start: vi.fn(), pending: null }),
}));

const managed = {
  id: "managed",
  managed_ready: true,
  credential: {
    mode: "none",
    kind: "managed_vendor",
    label: "Managed by Future AGI",
    managed_by_platform: true,
    managed_ready: true,
  },
  connect: { served: true, state: "ready" },
};
const ownKey = {
  id: "api-key",
  credential: { mode: "shared", kind: "api_key", label: "API key" },
};
const app = { id: "example", name: "Example", default_provider: "managed" };

const NOT_LISTED = "Example could not list its tools. Try connecting again.";
const NO_GATEWAY = "The gateway could not be reached. Try connecting again.";
const NOT_AVAILABLE =
  "This managed connector is not available on this deployment.";
const USE_OWN_KEY = `${NOT_AVAILABLE} Try connecting with your own API key instead.`;

async function refusal(
  error: { code?: string; statusCode: number },
  providers: object[],
) {
  add.mockRejectedValue({ message: "the backend's own words", ...error });
  renderMcp(
    <ConnectForm
      gatewayId="gw-1"
      app={app}
      provider={managed}
      providers={providers}
      onProvider={() => {}}
      mcp={{ state: "on" }}
    />,
  );
  await userEvent.click(
    screen.getByRole("button", { name: /^(Connect|Enable)/ }),
  );
  return (await screen.findByRole("alert")).textContent;
}

beforeEach(() => {
  add.mockReset();
});

describe.each([
  ["with an own-key provider", [managed, ownKey], USE_OWN_KEY],
  ["without an own-key provider", [managed], NOT_AVAILABLE],
])("a refused managed add %s", (_name, providers, unavailable) => {
  it.each([
    ["connector_tool_listing_failed", 502, NOT_LISTED],
    ["gateway_unreachable", 502, NO_GATEWAY],
  ])("%s says to try again", async (code, statusCode, text) => {
    expect(await refusal({ code, statusCode }, providers)).toBe(text);
  });

  it.each([
    ["connector_credential_rejected", 400],
    ["managed_vendor_key_not_configured", 503],
    ["connector_already_added", 409],
    [undefined, 503],
  ])("%s (%i) keeps its text", async (code, statusCode) => {
    expect(await refusal({ code, statusCode }, providers)).toBe(unavailable);
  });
});
