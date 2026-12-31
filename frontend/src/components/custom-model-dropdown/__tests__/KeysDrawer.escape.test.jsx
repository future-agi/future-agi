/* eslint-disable react/prop-types -- stand-ins take the real components' props */
// Escape closes the "Configure API keys" drawer wherever the focus is, and
// only when nothing on top of it needs the key first.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: vi.fn(), delete: vi.fn() },
  endpoints: {
    develop: { apiKey: { status: "/api-keys/status/" } },
    settings: { customModal: { getCustomModal: "/custom-models/" } },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// Like the real card, the key field cancels its own edit on Escape.
vi.mock("src/sections/develop-detail/Common/ConfigureKeys/KeyCard", () => ({
  default: ({ data, onDeleteClick }) => (
    <div>
      <input
        aria-label={`${data.provider} key`}
        onKeyDown={(event) => {
          if (event.key === "Escape") event.preventDefault();
        }}
      />
      <button type="button" onClick={onDeleteClick}>
        Remove {data.provider}
      </button>
    </div>
  ),
}));
vi.mock("../CloudProviderCard", () => ({ default: () => null }));
vi.mock("../CustomModalKeyCard", () => ({ default: () => null }));

import SideDrawer from "src/components/side-drawer";
import KeysDrawer from "../KeysDrawer";

const pressEscape = (element) =>
  fireEvent.keyDown(element, { key: "Escape", code: "Escape" });

beforeEach(() => {
  mocks.get.mockReset();
  mocks.get.mockImplementation((url) =>
    Promise.resolve(
      url === "/api-keys/status/"
        ? {
            data: {
              result: {
                providers: [
                  {
                    provider: "openai",
                    type: "text",
                    has_key: true,
                    masked_key: "sk-****",
                  },
                ],
              },
            },
          }
        : { data: { results: [] } },
    ),
  );
});

describe("KeysDrawer and Escape", () => {
  it("closes once when the focus is inside the drawer", () => {
    const onClose = vi.fn();
    render(<KeysDrawer open onClose={onClose} />);

    pressEscape(screen.getByPlaceholderText("Search API provider"));

    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["nothing", () => document.body],
    ["the page behind it", () => screen.getByText("Page behind")],
  ])("closes once when the focus is on %s", (_, target) => {
    const onClose = vi.fn();
    render(
      <>
        <button type="button">Page behind</button>
        <KeysDrawer open onClose={onClose} />
      </>,
    );

    pressEscape(target());

    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("ignores other keys, and Escape while it is closed", () => {
    const onClose = vi.fn();
    const { rerender } = render(<KeysDrawer open onClose={onClose} />);
    fireEvent.keyDown(document.body, { key: "Enter" });

    rerender(<KeysDrawer open={false} onClose={onClose} />);
    pressEscape(document.body);

    expect(onClose).not.toHaveBeenCalled();
  });

  it("stays open when a key field uses Escape to cancel its edit", async () => {
    const onClose = vi.fn();
    render(<KeysDrawer open onClose={onClose} />);

    pressEscape(await screen.findByLabelText("openai key"));

    expect(onClose).not.toHaveBeenCalled();
  });

  it("closes only the delete dialog first, then the drawer", async () => {
    const onClose = vi.fn();
    render(<KeysDrawer open onClose={onClose} />);
    fireEvent.click(
      await screen.findByRole("button", { name: "Remove openai" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Delete API key",
    });

    pressEscape(document.body);
    expect(onClose).not.toHaveBeenCalled();

    pressEscape(dialog);
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByText("Configure API keys")).toBeInTheDocument();

    pressEscape(document.body);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("stays open while another drawer covers it", () => {
    const onClose = vi.fn();
    const onCoverClose = vi.fn();
    const { rerender } = render(
      <>
        <KeysDrawer open onClose={onClose} />
        <SideDrawer open onClose={onCoverClose}>
          <p>Drawer on top</p>
        </SideDrawer>
      </>,
    );

    pressEscape(document.body);
    pressEscape(screen.getByPlaceholderText("Search API provider"));
    expect(onClose).not.toHaveBeenCalled();

    pressEscape(screen.getByText("Drawer on top"));
    expect(onCoverClose).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();

    rerender(
      <>
        <KeysDrawer open onClose={onClose} />
      </>,
    );
    pressEscape(document.body);
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
