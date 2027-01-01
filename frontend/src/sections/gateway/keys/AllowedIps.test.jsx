import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";

import AllowedIpsField from "./AllowedIpsField";
import CreateKeyDialog from "./CreateKeyDialog";
import EditKeyDialog from "./EditKeyDialog";

const state = vi.hoisted(() => ({
  update: vi.fn(),
  create: vi.fn(),
  // One function for every render, as the real hook gives.
  reset: vi.fn(),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useUpdateApiKey: () => ({ mutateAsync: state.update, reset: state.reset }),
  useCreateApiKey: () => state.create,
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./hooks/useKeyProviderOptions", () => ({
  useKeyProviderOptions: () => ({ options: ["openai"], labelFor: (id) => id }),
}));

const key = {
  id: "key-a",
  name: "CI key",
  owner: "ops",
  allowedIps: ["203.0.113.0/24"],
};
// What the API answers for an address it does not take.
const refusal = {
  response: {
    status: 400,
    data: {
      message: "allowed_ips: Invalid IP address or CIDR range: '10.0.0'",
    },
  },
  message: "allowed_ips: Invalid IP address or CIDR range: '10.0.0'",
};
const REASON = "Invalid IP address or CIDR range: '10.0.0'";

const field = () =>
  screen.getByRole("combobox", { name: "Allowed IP addresses" });
const click = (user, name) => user.click(screen.getByRole("button", { name }));
const edit = (keyData = key) =>
  render(
    <EditKeyDialog open onClose={vi.fn()} keyData={keyData} gatewayId="gw" />,
  );
const create = () =>
  render(
    <CreateKeyDialog
      open
      onClose={vi.fn()}
      onCreated={vi.fn()}
      gatewayId="gw"
      organizationId="org"
    />,
  );

beforeEach(() => {
  state.update.mockReset().mockResolvedValue({ id: "key-a" });
  state.create.mockReset().mockResolvedValue({ id: "key-b", key: "synthetic" });
});

describe("Edit key: allowed IP addresses", () => {
  it("shows the addresses the key is limited to", () => {
    edit();
    expect(screen.getByText("203.0.113.0/24")).toBeVisible();
  });

  it("leaves the limit out of a save that did not touch it", async () => {
    const user = userEvent.setup();
    edit();
    await user.type(screen.getByRole("textbox", { name: "Owner" }), "-team");
    await click(user, "Save changes");
    expect(state.update).toHaveBeenCalledTimes(1);
    expect(state.update.mock.calls[0][0]).toMatchObject({ owner: "ops-team" });
    expect(state.update.mock.calls[0][0]).not.toHaveProperty("allowed_ips");
  });

  it("saves an address that was typed without pressing Enter", async () => {
    const user = userEvent.setup();
    edit();
    await user.type(field(), "2001:db8::1");
    await click(user, "Save changes");
    expect(state.update.mock.calls[0][0].allowed_ips).toEqual([
      "203.0.113.0/24",
      "2001:db8::1",
    ]);
  });

  it("removes the limit with an empty list", async () => {
    const user = userEvent.setup();
    edit();
    await user.click(field());
    await user.keyboard("{Backspace}");
    await click(user, "Save changes");
    expect(state.update.mock.calls[0][0].allowed_ips).toEqual([]);
  });

  it("shows a refused address at its field until the list changes", async () => {
    state.update.mockRejectedValue(refusal);
    const user = userEvent.setup();
    edit();
    await user.type(field(), "10.0.0{Enter}");
    await click(user, "Save changes");
    expect(await screen.findByText(REASON)).toBeVisible();
    expect(field()).toBeInvalid();
    expect(screen.queryByRole("alert")).toBeNull();

    await user.click(field());
    await user.keyboard("{Backspace}");
    await waitFor(() => expect(screen.queryByText(REASON)).toBeNull());
  });

  it("keeps the list as it was sent until the answer is in", async () => {
    let refuse;
    state.update.mockReturnValue(
      new Promise((_, reject) => {
        refuse = () => reject(refusal);
      }),
    );
    const user = userEvent.setup();
    edit();
    await user.type(field(), "10.0.0{Enter}");
    await click(user, "Save changes");
    expect(field()).toBeDisabled();
    refuse();
    expect(await screen.findByText(REASON)).toBeVisible();
    expect(field()).toBeEnabled();
  });
});

describe("Create key: allowed IP addresses", () => {
  it("sends the addresses, and none when the field is empty", async () => {
    const user = userEvent.setup();
    const view = create();
    await user.type(screen.getByRole("textbox", { name: /^Name/ }), "limited");
    await user.type(field(), "10.0.0.0/8{Enter}");
    await click(user, "Create key");
    expect(state.create.mock.calls[0][0].allowed_ips).toEqual(["10.0.0.0/8"]);
    view.unmount();

    create();
    await user.type(screen.getByRole("textbox", { name: /^Name/ }), "open");
    await click(user, "Create key");
    expect(state.create.mock.calls[1][0]).not.toHaveProperty("allowed_ips");
  });

  it("shows a refused address at its field", async () => {
    state.create.mockRejectedValue(refusal);
    const user = userEvent.setup();
    create();
    await user.type(screen.getByRole("textbox", { name: /^Name/ }), "limited");
    await user.type(field(), "10.0.0{Enter}");
    await click(user, "Create key");
    expect(await screen.findByText(REASON)).toBeVisible();
    expect(field()).toBeInvalid();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("AllowedIpsField", () => {
  it("splits a pasted list into its addresses", async () => {
    const onChange = vi.fn();
    const user = userEvent.setup();
    render(<AllowedIpsField value={["10.1.1.1"]} onChange={onChange} />);
    await user.click(field());
    // A browser puts a space where the pasted text has a line break.
    await user.paste("10.1.1.1, 10.1.1.2 2001:db8::/32");
    await user.keyboard("{Enter}");
    expect(onChange).toHaveBeenLastCalledWith([
      "10.1.1.1",
      "10.1.1.2",
      "2001:db8::/32",
    ]);
  });
});
