import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import EditKeyDialog from "./EditKeyDialog";

const state = vi.hoisted(() => ({
  mutate: vi.fn(() => new Promise(() => {})),
  reset: vi.fn(),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useUpdateApiKey: () => ({
    mutateAsync: state.mutate,
    reset: state.reset,
    error: null,
    isError: false,
  }),
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./AllowedProvidersField", () => ({ default: () => null }));

const unnamed = {
  id: "key-u",
  name: "",
  keyPrefix: "sk-agentcc-2e8b…7f30",
  owner: "ops",
};
const show = (keyData) =>
  render(
    <EditKeyDialog open onClose={vi.fn()} keyData={keyData} gatewayId="gw" />,
  );
const save = () =>
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

beforeEach(() => {
  state.mutate.mockReset();
});

describe("EditKeyDialog says which key it edits", () => {
  it("names an unnamed key as Unnamed key with its prefix", () => {
    show(unnamed);
    const dialog = screen.getByRole("dialog", {
      name: "Edit Unnamed key sk-agentcc-2e8b…7f30",
    });
    expect(dialog).toHaveTextContent("Unnamed key");
    expect(dialog).toHaveTextContent("sk-agentcc-2e8b…7f30");
  });

  it("names a named key by its name and prefix", () => {
    show({ id: "k", name: "prod-backend", keyPrefix: "sk-agentcc-1111…2222" });
    expect(
      screen.getByRole("dialog", {
        name: "Edit prod-backend sk-agentcc-1111…2222",
      }),
    ).toBeInTheDocument();
  });

  it("saves other changes to an unnamed key without forcing a name", () => {
    show(unnamed);
    fireEvent.change(screen.getByLabelText("Owner"), {
      target: { value: "platform" },
    });
    save();
    expect(
      screen.queryByText(
        "A key with a name cannot go back to Unnamed key. Enter a name.",
      ),
    ).toBeNull();
    expect(state.mutate).toHaveBeenCalledTimes(1);
    const [payload] = state.mutate.mock.calls[0];
    expect(payload).toMatchObject({ keyId: "key-u", owner: "platform" });
    expect(payload).not.toHaveProperty("name");
  });

  it("still asks for a name when a named key's name is cleared", () => {
    show({ id: "k", name: "prod-backend", keyPrefix: "sk-agentcc-1111…2222" });
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "" } });
    save();
    expect(
      screen.getByText(
        "A key with a name cannot go back to Unnamed key. Enter a name.",
      ),
    ).toBeVisible();
    expect(state.mutate).not.toHaveBeenCalled();
  });
});
