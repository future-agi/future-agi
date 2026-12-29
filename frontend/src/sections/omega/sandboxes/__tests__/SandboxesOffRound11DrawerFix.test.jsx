import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { createAssertionMinter } from "src/sections/omega/shared/sessionAssertion";

import { createSandboxesApi } from "../api/sandboxesApi";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import { formatExactTime } from "../lib/format";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
  }),
}));

afterEach(() => vi.restoreAllMocks());

function template(id, overrides) {
  return { ...CAPS_V2.templates.find((item) => item.id === id), ...overrides };
}

function capsWithTemplates(alternatives, workspaceCanOfferMedium) {
  return {
    ...CAPS_V2,
    images: [],
    settings: { canEdit: false },
    sizes: CAPS_V2.sizes.map((size) =>
      size.id === "small"
        ? size
        : {
            ...size,
            available: false,
            refusedBy:
              workspaceCanOfferMedium && size.id === "medium"
                ? "workspace"
                : "host",
          },
    ),
    templates: [
      template("browser", {
        available: false,
        refusedBy: "size",
        minSize: "large",
      }),
      ...alternatives,
    ],
    createRefusal: { field: "template", reason: "No template can run." },
  };
}

function openDrawer(caps, { onCheckAgain, settingsReadable = true } = {}) {
  const view = settingsView({
    caps,
    canEdit: caps.settings.canEdit,
    settings: { sizes: ["small"], templates: ["browser"], images: [] },
  });
  const api = fakeApi({
    settings: vi.fn(async () => {
      if (!settingsReadable) throw Object.assign(new Error(), { status: 403 });
      return { ...view, operator: { ...view.operator, images: [] } };
    }),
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

const needsLarge = template("omega-agent", {
  available: false,
  refusedBy: "workspace",
  minSize: "large",
});

describe("R11 blocked drawer follow-up", () => {
  it.each([true, false])(
    "requests a compatible size from the deployment admin when no template fits (Settings readable: %s)",
    async (settingsReadable) => {
      const caps = capsWithTemplates([needsLarge]);
      caps.templates[0] = { ...caps.templates[0], minSize: "medium" };
      const drawer = openDrawer(caps, { settingsReadable });

      await waitFor(() =>
        expect(drawer.getByTestId("blocked-create-request")).toHaveTextContent(
          "Browser needs at least Medium, but no size it fits can run here. Could you make a compatible size available for our Acme Labs workspace?",
        ),
      );
      expect(
        drawer.getByRole("button", {
          name: "Copy request for your deployment admin",
        }),
      ).toHaveClass("MuiButton-contained");
      expect(drawer.getByText("For: your deployment admin")).toBeVisible();
      expect(drawer.getByTestId("blocked-create-template")).toHaveTextContent(
        "Browser and Omega agent can't run here.",
      );
      expect(
        drawer.getByRole("button", { name: "Launch Sandbox" }),
      ).toBeDisabled();
    },
  );

  it("only suggests unoffered templates that fit a size already offered", async () => {
    const caps = capsWithTemplates([
      needsLarge,
      template("python-data", { available: false, refusedBy: "workspace" }),
    ]);
    const drawer = openDrawer(caps);

    expect(
      await drawer.findByRole("button", {
        name: "Copy request for your workspace admin",
      }),
    ).toBeVisible();
    const preview = drawer.getByTestId("blocked-create-request");
    expect(preview).toHaveTextContent("Please consider Python data.");
    expect(preview).not.toHaveTextContent("Omega agent");
  });

  it("asks the workspace admin to offer both the template and its size when both are held back", async () => {
    const caps = capsWithTemplates(
      [{ ...needsLarge, minSize: "medium" }],
      true,
    );
    const drawer = openDrawer(caps);

    expect(
      await drawer.findByRole("button", {
        name: "Copy request for your workspace admin",
      }),
    ).toBeVisible();
    expect(drawer.getByTestId("blocked-create-request")).toHaveTextContent(
      "offer Medium and the Omega agent template",
    );
  });

  it.each([
    [
      "does not answer",
      Object.assign(new Error("Network Error"), {
        transportCode: "ERR_NETWORK",
      }),
      "The Omega session exchange didn’t get a response, so the sandbox check couldn’t start.",
      "Check your connection, then try again.",
    ],
    [
      "returns HTTP 503",
      { statusCode: 503 },
      "The Omega session exchange returned HTTP 503, so the sandbox check couldn’t start.",
      "Try again in a moment.",
    ],
  ])(
    "says the sandbox check could not start when the session exchange %s",
    async (_, transportError, cause, next) => {
      const now = Date.UTC(2026, 10, 27, 14, 32, 5);
      vi.spyOn(Date, "now").mockReturnValue(now);
      const post = vi.fn().mockRejectedValue(transportError);
      const fetchImpl = vi.fn();
      const client = createOmegaClient({
        mintAssertion: createAssertionMinter({ post }),
        fetchImpl,
      });
      const api = createSandboxesApi(client);
      const caps = capsWithTemplates([]);
      const drawer = openDrawer(
        { ...caps, settings: { canEdit: true } },
        { onCheckAgain: api.list },
      );

      fireEvent.click(
        await drawer.findByRole("button", { name: "Check again" }),
      );
      const result = within(await drawer.findByRole("status"));
      expect(post).toHaveBeenCalledTimes(1);
      expect(
        fetchImpl.mock.calls.filter(([url]) => url !== "/omega/api/healthz"),
      ).toEqual([]);
      for (const [, init] of fetchImpl.mock.calls) {
        expect(init?.redirect).toBe("manual");
      }
      expect(result.getByText(cause)).toBeVisible();
      expect(
        result.getByText(
          `Tried to start an Omega session at ${formatExactTime(new Date(now).toISOString())}.`,
        ),
      ).toBeVisible();
      expect(result.getByText(next)).toBeVisible();
      expect(
        result.queryByText(/cause is unknown|deployment admin/i),
      ).toBeNull();
      expect(
        drawer.getByRole("button", { name: "Launch Sandbox" }),
      ).toBeDisabled();
    },
  );
});
