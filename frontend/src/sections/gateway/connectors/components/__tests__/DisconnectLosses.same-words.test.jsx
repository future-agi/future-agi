import React from "react";
import { expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import DisconnectLosses from "../DisconnectLosses";
import { orgRemovalScope } from "../disconnect-losses";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const makeApp = (credential, vendor = "Slate Labs") => ({
  id: "slate-mail",
  name: "Slate Mail",
  vendor: { name: vendor },
  servers: [
    {
      server_id: "internal-server",
      provider: "method",
      credential_mode: credential.mode,
    },
  ],
  providers: [
    {
      id: "method",
      credential,
      connect: { configure_oauth: credential.kind === "oauth" },
    },
  ],
});

it.each([
  [
    { kind: "oauth", mode: "per_user" },
    "Disconnect Slate Mail for everyone?",
    "Disconnect for everyone",
    "Vendor accounts and data will not be deleted.",
  ],
  [
    { kind: "api_key", mode: "shared" },
    "Disconnect Slate Mail?",
    "Disconnect app",
    "Future AGI removes the stored key. This does not revoke it at Slate Labs. To revoke it, use your Slate Labs account settings.",
  ],
  [
    { kind: "none", mode: "none" },
    "Disconnect Slate Mail?",
    "Disconnect app",
    "Connecting again starts a fresh setup. Removed tool rules are not restored.",
  ],
])(
  "names only proved review examples for %j",
  (credential, title, label, disclosure) => {
    const app = makeApp(credential);
    const onConfirm = vi.fn();
    render(
      <DisconnectLosses
        open
        app={app}
        action={orgRemovalScope(app)}
        onClose={vi.fn()}
        onConfirm={onConfirm}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: title });
    expect(dialog).toHaveTextContent(disclosure);
    expect(dialog).toHaveTextContent(
      "This does not directly edit other apps’ saved tool rules.",
    );
    expect(dialog).toHaveTextContent(
      "Agents may still have access until the gateway confirms the change.",
    );
    expect(dialog).not.toHaveTextContent(
      /internal-server|immediately|still valid|publisher/,
    );
    within(dialog).getByRole("button", { name: label }).click();
    expect(onConfirm).toHaveBeenCalledTimes(1);
  },
);

it("uses the catalog app name if the key vendor is not listed", () => {
  const app = makeApp({ kind: "api_key", mode: "shared" }, null);
  render(
    <DisconnectLosses
      open
      app={app}
      action={orgRemovalScope(app)}
      onClose={vi.fn()}
      onConfirm={vi.fn()}
    />,
  );
  expect(screen.getByRole("dialog")).toHaveTextContent(
    "To revoke it, use your Slate Mail account settings.",
  );
});
