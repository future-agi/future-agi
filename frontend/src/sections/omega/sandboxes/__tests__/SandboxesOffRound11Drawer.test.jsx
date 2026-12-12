import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import { formatExactTime } from "../lib/format";
import { sandboxSettingsHref } from "../lib/links";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
  }),
}));

afterEach(() => vi.restoreAllMocks());

function browserCaps({ canEdit, refusedBy }) {
  const browser = CAPS_V2.templates.find(({ id }) => id === "browser");
  return {
    ...CAPS_V2,
    settings: { canEdit },
    sizes: CAPS_V2.sizes.map((size) => {
      if (size.id === "small") return size;
      return {
        ...size,
        available: false,
        refusedBy: size.id === "medium" ? refusedBy : "host",
      };
    }),
    templates: [{ ...browser, available: false, refusedBy: "size" }],
    createRefusal: { field: "template", reason: "No template can run." },
  };
}

function open(caps, { onCheckAgain } = {}) {
  // A readable Settings response is not permission to edit it.
  const api = fakeApi({
    settings: vi.fn(async () =>
      settingsView({ caps, canEdit: caps.settings.canEdit }),
    ),
  });
  renderSandboxes(
    <CreateSandboxDrawer
      open
      caps={caps}
      onClose={vi.fn()}
      onCreated={vi.fn()}
      onCheckAgain={onCheckAgain}
    />,
    { api },
  );
  return within(screen.getByTestId("create-sandbox-drawer"));
}

describe("R11 blocked create drawer", () => {
  it.each([
    ["workspace", "workspace"],
    ["host", "deployment"],
  ])(
    "previews a member request for a size refused by %s for their %s admin",
    async (refusedBy, recipient) => {
      const clipboard = vi.fn().mockResolvedValue(undefined);
      const previous = Object.getOwnPropertyDescriptor(navigator, "clipboard");
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: { writeText: clipboard },
      });
      try {
        const drawer = open(browserCaps({ canEdit: false, refusedBy }));
        const copy = await drawer.findByRole("button", {
          name: `Copy request for your ${recipient} admin`,
        });
        expect(copy).toHaveClass("MuiButton-contained");
        expect(drawer.getByText(`For: your ${recipient} admin`)).toBeVisible();
        expect(
          drawer.queryByRole("button", { name: "Open sandbox settings" }),
        ).not.toBeInTheDocument();
        const preview = drawer.getByTestId("blocked-create-request");
        expect(preview).toHaveTextContent("our Acme Labs workspace");
        expect(preview).toHaveTextContent(
          refusedBy === "workspace"
            ? "offer Medium so Browser can run"
            : "Browser needs at least Medium, but no size it fits can run here.",
        );
        expect(clipboard).not.toHaveBeenCalled();
        fireEvent.click(copy);
        await waitFor(() =>
          expect(clipboard).toHaveBeenCalledExactlyOnceWith(
            preview.textContent,
          ),
        );
      } finally {
        if (previous) Object.defineProperty(navigator, "clipboard", previous);
        else Reflect.deleteProperty(navigator, "clipboard");
      }
    },
  );

  it("takes an admin to Sizes when offering a size would let the template run", async () => {
    const drawer = open(browserCaps({ canEdit: true, refusedBy: "workspace" }));
    const settings = await drawer.findByRole("button", {
      name: "Open sandbox settings",
    });
    expect(settings).toHaveClass("MuiButton-contained");
    expect(drawer.getByText(/offer Medium so Browser can run/i)).toBeVisible();
    expect(drawer.queryByRole("button", { name: /copy request/i })).toBeNull();
    fireEvent.click(settings);
    const location = screen.getByTestId("location");
    expect(`${location.textContent}${location.dataset.hash}`).toBe(
      sandboxSettingsHref("sizes"),
    );
  });

  it.each([
    [
      "an HTTP 504",
      new OmegaError({ state: "unavailable", status: 504 }),
      "The sandbox service took too long to answer (HTTP 504).",
      "Try again in a moment.",
      false,
    ],
    [
      "a timeout without an HTTP response",
      new DOMException("The request timed out", "TimeoutError"),
      "The check timed out before the sandbox service answered.",
      "Try again in a moment.",
      true,
    ],
    ...[
      ["a fetch error", new TypeError("Failed to fetch")],
      [
        "a normalized network error",
        new OmegaError({ state: "unavailable", code: "network_error" }),
      ],
      ["a network state", new OmegaError({ state: "network" })],
      ["an offline state", new OmegaError({ state: "offline" })],
    ].map(([label, error]) => [
      label,
      error,
      "Your browser couldn't reach the server, so nothing was checked.",
      "Check your connection, then try again.",
      true,
    ]),
  ])(
    "explains %s with a timed check result",
    async (_, error, cause, next, rejects) => {
      const now = Date.UTC(2026, 10, 27, 14, 32, 5);
      vi.spyOn(Date, "now").mockReturnValue(now);
      const onCheckAgain = rejects
        ? vi.fn().mockRejectedValue(error)
        : vi.fn().mockResolvedValue({ isError: true, error });
      const drawer = open(
        {
          ...CAPS_V2,
          sizes: CAPS_V2.sizes.map((size) => ({
            ...size,
            available: false,
            refusedBy: "host",
          })),
          createRefusal: { field: "size", reason: "No size can run." },
        },
        { onCheckAgain },
      );
      fireEvent.click(
        await drawer.findByRole("button", { name: "Check again" }),
      );
      const result = within(await drawer.findByRole("status"));
      expect(result.getByText(cause)).toBeVisible();
      expect(result.getByText("Couldn't confirm availability")).toBeVisible();
      expect(
        result.getByText(
          `Tried the sandbox service at ${formatExactTime(new Date(now).toISOString())}.`,
        ),
      ).toBeVisible();
      expect(result.getByText(next)).toBeVisible();
      expect(result.queryByText(/cause is unknown/i)).not.toBeInTheDocument();
      expect(
        drawer.getByRole("button", { name: "Launch Sandbox" }),
      ).toBeDisabled();
    },
  );
});
