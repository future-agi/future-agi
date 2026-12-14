import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import userEvent, {
  PointerEventsCheckLevel,
} from "@testing-library/user-event";

import { palette } from "src/theme/palette";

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

const provider = {
  id: "example-mcp",
  credential: { mode: "shared", kind: "bearer", label: "API key" },
};
const app = { id: "example", name: "Example", default_provider: provider.id };
const missing = "Enter the API key to connect.";

function show(state, server, props = {}) {
  return renderMcp(
    <ConnectForm
      gatewayId="gw-1"
      app={app}
      provider={provider}
      providers={[provider]}
      onProvider={() => {}}
      mcp={{ state }}
      server={server}
      {...props}
    />,
  );
}

beforeEach(() => {
  add.mockReset();
});

describe("key presence gates connect", () => {
  it.each([
    ["on", "Connect"],
    ["off", "Connect and turn on connectors"],
  ])("waits for a nonblank key with connectors %s", async (state, label) => {
    show(state);
    const user = userEvent.setup();
    const field = screen.getByLabelText("API key");
    const button = screen.getByRole("button", { name: label });
    expect(button).toBeDisabled();
    expect(field).toHaveAccessibleDescription(expect.stringContaining(missing));

    await user.type(field, "   ");
    expect(button).toBeDisabled();
    fireEvent.submit(field.form);
    expect(add).not.toHaveBeenCalled();
    expect(screen.getByText(missing)).toBeVisible();

    await user.clear(field);
    await user.type(field, "example-test-key");
    expect(button).toBeEnabled();
    expect(screen.queryByText(missing)).not.toBeInTheDocument();
    await user.clear(field);
    expect(button).toBeDisabled();
  });

  it("keeps refused bytes masked and blocks click and Enter until a valid change", async () => {
    add.mockRejectedValue({ code: "connector_credential_rejected" });
    show("off");
    const user = userEvent.setup();
    const field = screen.getByLabelText("API key");
    const button = screen.getByRole("button", {
      name: "Connect and turn on connectors",
    });
    await user.type(field, "example-rejected-key");
    await user.click(button);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Example did not accept this API key. Enter a different key to try again.",
    );
    expect(field).toHaveAttribute("type", "password");
    expect(field).toHaveValue("example-rejected-key");
    expect(field).toHaveFocus();
    expect(field).toHaveAttribute("aria-invalid", "true");

    const clickDisabled = userEvent.setup({
      pointerEventsCheck: PointerEventsCheckLevel.Never,
    });
    async function expectIneligible(value) {
      fireEvent.change(field, { target: { value } });
      expect(button).toBeDisabled();
      await clickDisabled.click(button);
      field.focus();
      await user.keyboard("{Enter}");
      fireEvent.submit(field.form);
      expect(add).toHaveBeenCalledTimes(1);
    }

    await expectIneligible("example-rejected-key");
    await expectIneligible("");
    await expectIneligible("   ");
    await expectIneligible("example-rejected-key ");
    await expectIneligible("example-	rejected-key");
    await expectIneligible("x".repeat(8193));
    fireEvent.change(field, { target: { value: "example-rejected-keY" } });
    expect(button).toBeEnabled();
    await expectIneligible("example-rejected-key");

    add.mockResolvedValue({});
    await user.clear(field);
    await user.type(field, "example-corrected-key");
    await user.click(button);
    expect(add).toHaveBeenLastCalledWith(
      app.id,
      expect.objectContaining({
        credential: { value: "example-corrected-key" },
      }),
    );
  });

  it("names both account modes when the sign-in alternative supports both", () => {
    const alternative = {
      id: "example-sign-in",
      credential: { mode: "per_user", kind: "oauth" },
      account_modes: ["user", "agent"],
    };
    renderMcp(
      <ConnectForm
        gatewayId="gw-1"
        app={app}
        provider={provider}
        providers={[provider, alternative]}
        onProvider={() => {}}
        mcp={{ state: "on" }}
      />,
    );
    const label = "Sign in · Each person's own account or one shared account";
    expect(screen.getByRole("radio", { name: label })).toBeInTheDocument();
    expect(screen.getByText(label)).toBeVisible();
  });

  it("uses primary text for both radio group labels in dark mode", () => {
    const alternative = {
      id: "example-sign-in",
      credential: { mode: "per_user", kind: "oauth" },
      account_modes: ["user", "agent"],
    };
    renderMcp(
      <ConnectForm
        gatewayId="gw-1"
        app={app}
        provider={alternative}
        providers={[provider, alternative]}
        onProvider={() => {}}
        mcp={{ state: "on" }}
      />,
      { mode: "dark" },
    );
    for (const name of ["Connect with", "Accounts"]) {
      expect(screen.getByRole("radiogroup", { name })).toBeVisible();
      expect(screen.getByText(name)).toHaveStyle({
        color: palette("dark").text.primary,
      });
    }
  });

  it("gates saving a key for an app already added", async () => {
    show("on", { server_id: "example" });
    const button = screen.getByRole("button", { name: "Save key" });
    expect(button).toBeDisabled();
    expect(screen.getByText("Enter the API key to save it.")).toBeVisible();
    await userEvent.type(screen.getByLabelText("API key"), "example-test-key");
    expect(button).toBeEnabled();
  });
});

it("blocks a stale refused key at the form boundary even on a native submit", async () => {
  add.mockRejectedValue({ code: "connector_credential_rejected" });
  show("on");
  const user = userEvent.setup();
  const field = screen.getByLabelText("API key");
  const button = screen.getByRole("button", { name: "Connect" });
  await user.type(field, "sk-test-synthetic-0001");
  await user.click(button);
  await screen.findByRole("alert");
  expect(button).toBeDisabled();
  fireEvent.submit(field.form);
  expect(add).toHaveBeenCalledTimes(1);
  await user.clear(field);
  await user.type(field, "sk-test-synthetic-0001");
  expect(button).toBeDisabled();
  await user.type(field, "x");
  expect(button).toBeEnabled();
});

it.each([
  ["on", "Connect"],
  ["off", "Connect and turn on connectors"],
  ["unread", "Connect"],
])(
  "waits for the switch to settle %s without sending the key",
  async (state, label) => {
    const form = (mcpState) => (
      <ConnectForm
        gatewayId="gw-1"
        app={app}
        provider={provider}
        providers={[provider]}
        onProvider={() => {}}
        mcp={{ state: mcpState, saved: 1 }}
      />
    );
    const view = renderMcp(form("loading"));
    const user = userEvent.setup();
    const field = screen.getByLabelText("API key");
    await user.type(field, "sk-test-synthetic-0001");
    expect(
      screen.getByText("Checking whether connectors are on…"),
    ).toBeVisible();
    const waiting = screen.getByRole("button", { name: "Connect" });
    expect(waiting).toBeDisabled();
    await userEvent
      .setup({ pointerEventsCheck: PointerEventsCheckLevel.Never })
      .click(waiting);
    field.focus();
    await user.keyboard("{Enter}");
    fireEvent.submit(field.form);
    expect(add).not.toHaveBeenCalled();

    view.rerender(form(state));
    expect(screen.getByRole("button", { name: label })).toBeEnabled();
    if (state === "off") {
      expect(
        screen.getByText(
          "Connecting this app turns on connectors for this organization.",
        ),
      ).toBeVisible();
      expect(
        screen.getByText(
          "Turning connectors on also activates 1 saved server.",
        ),
      ).toBeVisible();
    } else if (state === "unread") {
      expect(
        screen.getByText(
          "If connectors are off, connecting this app turns them on.",
        ),
      ).toBeVisible();
    }
    expect(add).not.toHaveBeenCalled();
  },
);

it("clears the old field and draft on credential scope change", async () => {
  add.mockRejectedValue({ code: "connector_credential_rejected" });
  const onDirtyChange = vi.fn();
  const form = (credentialScope) => (
    <ConnectForm
      gatewayId="gw-1"
      app={app}
      provider={provider}
      providers={[provider]}
      credentialScope={credentialScope}
      onProvider={() => {}}
      onDirtyChange={onDirtyChange}
      mcp={{ state: "on" }}
    />
  );
  const view = renderMcp(form("org-a"));
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("API key"), "sk-test-synthetic-0001");
  await user.click(screen.getByRole("button", { name: "Connect" }));
  await screen.findByRole("alert");
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  view.rerender(form("org-b"));
  expect(screen.getByLabelText("API key")).toHaveValue("");
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  await user.type(screen.getByLabelText("API key"), "sk-test-synthetic-0001");
  expect(screen.getByRole("button", { name: "Connect" })).toBeEnabled();
});

it("keeps the rejected key ineligible when only the service address changes", async () => {
  add.mockRejectedValue({ code: "connector_credential_rejected" });
  show("on", undefined, {
    provider: {
      ...provider,
      url_variables: [
        {
          name: "Tenant",
          pattern: "[a-z]+",
          default: "alpha",
          description: "Use your tenant name.",
        },
      ],
    },
  });
  const user = userEvent.setup();
  const key = screen.getByLabelText("API key");
  const tenant = screen.getByLabelText("Tenant");
  const button = screen.getByRole("button", { name: "Connect" });
  await user.type(key, "sk-test-synthetic-0001");
  await user.click(button);
  await screen.findByRole("alert");
  await user.type(tenant, "beta");
  expect(button).toBeDisabled();
  fireEvent.submit(key.form);
  expect(add).toHaveBeenCalledTimes(1);
  await user.type(key, "x");
  await user.type(tenant, "!");
  expect(button).toBeDisabled();
  fireEvent.submit(key.form);
  expect(add).toHaveBeenCalledTimes(1);
  fireEvent.change(tenant, { target: { value: "beta" } });
  expect(button).toBeEnabled();
});
