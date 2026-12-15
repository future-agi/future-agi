import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import { formatExactTime } from "../lib/format";
import { sandboxSettingsHref } from "../lib/links";
import { createRefusalCopy, refusalRequestText } from "../lib/offerCopy";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
  }),
}));

function refused(field, { canEdit = true, deploymentOnly = false } = {}) {
  return {
    ...CAPS_V2,
    settings: { canEdit },
    networkModes: ["none"],
    createRefusal: {
      field,
      code: "sandboxes_unavailable",
      reason: `No ${field} can run.`,
    },
    ...(field === "size" && {
      sizes: CAPS_V2.sizes.map((size) =>
        deploymentOnly || ["large", "xl"].includes(size.id)
          ? { ...size, available: false, refusedBy: "host" }
          : { ...size, available: false, refusedBy: "workspace" },
      ),
    }),
    ...(field === "template" &&
      deploymentOnly && {
        templates: CAPS_V2.templates.map((template) => ({
          ...template,
          available: false,
          refusedBy: "host",
          reason: "This template's image is not on the container host yet.",
        })),
      }),
  };
}

function open(caps, { onCheckAgain, readSettings } = {}) {
  const api = fakeApi({
    settings: vi.fn(
      readSettings ??
        (async () => {
          if (!caps.settings.canEdit)
            throw Object.assign(new Error(), { status: 403 });
          return settingsView({ caps });
        }),
    ),
  });
  const onClose = vi.fn();
  renderSandboxes(
    <CreateSandboxDrawer
      open
      caps={caps}
      onClose={onClose}
      onCreated={vi.fn()}
      onCheckAgain={onCheckAgain}
    />,
    { api },
  );
  return { drawer: screen.getByTestId("create-sandbox-drawer"), api, onClose };
}

function expectOnePrimary(drawer, action) {
  const primary = within(drawer)
    .getAllByRole("button")
    .filter((button) => button.classList.contains("MuiButton-contained"));
  expect(primary).toEqual([action]);
}

let clipboard;
beforeEach(() => {
  clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
  });
});
afterEach(() => {
  if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
  vi.restoreAllMocks();
});

describe("R10 blocked create drawer", () => {
  it("uses full-height paper and shows what is missing instead of repeating the banner", () => {
    const caps = refused("size", { deploymentOnly: true });
    const { drawer } = open(caps);
    expect(getComputedStyle(drawer.closest(".MuiDrawer-paper")).height).toBe(
      "100%",
    );
    expect(getComputedStyle(drawer).height).toBe("100%");
    expect(within(drawer).getByText("New sandbox")).toHaveClass(
      "MuiTypography-m1",
    );
    expect(within(drawer).queryByTestId("create-refusal")).toBeNull();
    expect(drawer).not.toHaveTextContent(
      createRefusalCopy(caps.createRefusal).line,
    );
    expect(
      within(drawer).getByRole("heading", { name: "Creation is blocked" }),
    ).toBeVisible();
    expect(
      within(drawer).getByText(/machines that run sandboxes/i),
    ).toBeVisible();
  });

  it("names runnable and unavailable sizes and templates and lists the remaining options", () => {
    const { drawer } = open(refused("size"));
    const size = within(drawer).getByTestId("blocked-create-size");
    expect(size).toHaveTextContent(
      "Small and Medium can run here if offered in Settings.",
    );
    expect(size).toHaveTextContent("Large and XL can't run here.");
    expect(size).not.toHaveTextContent(/template/i);
    const template = within(drawer).getByTestId("blocked-create-template");
    expect(template).toHaveTextContent(
      "Base, Python data and Browser can run here.",
    );
    expect(template).toHaveTextContent("Omega agent can't run here.");
    expect(template).not.toHaveTextContent(/size/i);
    expect(
      within(drawer).getByTestId("blocked-create-network"),
    ).toHaveTextContent("Off only");
    expect(
      within(drawer).getByTestId("blocked-create-timeout"),
    ).toHaveTextContent("30 min by default");
    expect(within(drawer).queryByRole("combobox")).toBeNull();
  });

  it.each(["size", "template"])(
    "opens the refused %s card as the admin's only primary action",
    async (field) => {
      const { drawer } = open(refused(field), { onCheckAgain: vi.fn() });
      const view = within(drawer);
      const action = await view.findByRole("button", {
        name: "Open sandbox settings",
      });
      expectOnePrimary(drawer, action);
      expect(
        view.queryByRole("button", { name: /copy request|check again/i }),
      ).toBeNull();
      fireEvent.click(action);
      const location = screen.getByTestId("location");
      expect(`${location.textContent}${location.dataset.hash}`).toBe(
        sandboxSettingsHref(`${field}s`),
      );
    },
  );

  it("previews the workspace request before a member copies it", async () => {
    const { drawer } = open(refused("size", { canEdit: false }), {
      onCheckAgain: vi.fn(),
    });
    const view = within(drawer);
    const action = await view.findByRole("button", {
      name: "Copy request for your workspace admin",
    });
    expectOnePrimary(drawer, action);
    expect(view.getByText("For: your workspace admin")).toBeVisible();
    expect(view.getByText(/an Owner or Admin of Acme Labs/)).toBeVisible();
    const preview = view.getByTestId("blocked-create-request");
    expect(preview).toHaveTextContent(/Acme Labs workspace/);
    expect(preview).toHaveTextContent(/Small and Medium/);
    expect(preview).toHaveTextContent(/can't run here/);
    expect(view.queryByRole("button", { name: "Check again" })).toBeNull();
    expect(navigator.clipboard.writeText).not.toHaveBeenCalled();
    fireEvent.click(action);
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
        preview.textContent,
      ),
    );
    expect(
      await screen.findByText(
        "Request copied. Paste it to your workspace admin.",
      ),
    ).toBeVisible();
  });

  it("R10 verifier: waits for Settings before offering a request or a Settings link", async () => {
    const caps = refused("size");
    let reply;
    const pending = new Promise((resolve) => {
      reply = resolve;
    });
    const { drawer, api } = open(caps, { readSettings: () => pending });
    const view = within(drawer);
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    expect(
      view.queryByRole("button", {
        name: /copy request|open sandbox settings/i,
      }),
    ).toBeNull();
    expect(view.queryByTestId("blocked-create-request")).toBeNull();
    expect(view.getByRole("status")).toHaveTextContent(
      /checking sandbox settings/i,
    );
    reply(settingsView({ caps }));
    const action = await view.findByRole("button", {
      name: "Open sandbox settings",
    });
    expectOnePrimary(drawer, action);
    expect(view.queryByRole("status")).toBeNull();
  });

  it.each([
    ["workspace", "workspace"],
    ["host", "deployment"],
  ])(
    "R10 verifier: after a member's Settings refusal, Medium held back by %s means a request for their %s admin",
    async (refusedBy, recipient) => {
      const base = refused("template", {
        canEdit: false,
        deploymentOnly: true,
      });
      const caps = {
        ...base,
        sizes: base.sizes.map((size) =>
          size.id === "small"
            ? size
            : {
                ...size,
                available: false,
                refusedBy: size.id === "medium" ? refusedBy : "host",
              },
        ),
        templates: base.templates.map((template) =>
          template.id === "browser"
            ? {
                ...template,
                refusedBy: "size",
                reason:
                  "Needs at least Medium, which this workspace does not offer.",
              }
            : template,
        ),
      };
      const { drawer } = open(caps);
      const view = within(drawer);
      const action = await view.findByRole("button", {
        name: `Copy request for your ${recipient} admin`,
      });
      expectOnePrimary(drawer, action);
      expect(view.getByText(`For: your ${recipient} admin`)).toBeVisible();
      if (recipient === "workspace") {
        const preview = view.getByTestId("blocked-create-request");
        expect(preview).toHaveTextContent(/offer Medium so Browser can run/i);
        expect(view.getByTestId("blocked-create-template")).toHaveTextContent(
          "Browser can run here after a change in Settings.",
        );
      }
    },
  );

  it.each([true, false])(
    "previews the deployment request when Settings can't help (can edit: %s)",
    async (canEdit) => {
      const caps = refused("template", { canEdit, deploymentOnly: true });
      const { drawer } = open(caps, { onCheckAgain: vi.fn() });
      const view = within(drawer);
      const action = await view.findByRole("button", {
        name: "Copy request for your deployment admin",
      });
      expectOnePrimary(drawer, action);
      expect(view.getByText("For: your deployment admin")).toBeVisible();
      expect(
        view.getByText(
          /the person who runs Future AGI for your organization, often your IT or platform team/,
        ),
      ).toBeVisible();
      const preview = view.getByTestId("blocked-create-request");
      expect(preview).toHaveTextContent(
        refusalRequestText("Acme Labs", "template"),
      );
      const check = view.queryByRole("button", { name: "Check again" });
      if (canEdit) expect(check).toHaveClass("MuiButton-outlined");
      else expect(check).toBeNull();
      fireEvent.click(action);
      await waitFor(() =>
        expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
          preview.textContent,
        ),
      );
      expect(
        await screen.findByText(
          "Request copied. Paste it to your deployment admin.",
        ),
      ).toBeVisible();
    },
  );

  it("keeps Create disabled and explains why beside it", () => {
    const { drawer, api, onClose } = open(
      refused("template", { deploymentOnly: true }),
    );
    const view = within(drawer);
    const create = view.getByRole("button", { name: "Launch Sandbox" });
    expect(create).toBeDisabled();
    expect(create).toHaveAccessibleDescription(
      "Create is off until a template is available to use.",
    );
    fireEvent.click(create);
    expect(api.create).not.toHaveBeenCalled();
    fireEvent.click(view.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it.each([
    [
      "sandbox_host_unreachable",
      "The sandbox service couldn't reach the sandbox host.",
      false,
    ],
    [
      "sandbox_host_failed",
      "The sandbox host didn't respond successfully.",
      true,
    ],
    [
      "sandbox_host_refused",
      "The sandbox host rejected the sandbox service's request.",
      false,
    ],
    [undefined, "The cause is unknown.", false],
  ])(
    "R10 verifier: explains a failed recheck with reason %s without guessing",
    async (reason, message, rejects) => {
      const now = Date.UTC(2026, 10, 27, 14, 32, 5);
      vi.spyOn(Date, "now").mockReturnValue(now);
      const error = Object.assign(new Error(), {
        status: 503,
        ...(reason && { code: "sandboxes_unavailable", reason }),
      });
      const onCheckAgain = rejects
        ? vi.fn().mockRejectedValue(error)
        : vi.fn().mockResolvedValue({ isError: true, error });
      const { drawer } = open(refused("size", { deploymentOnly: true }), {
        onCheckAgain,
      });
      const view = within(drawer);
      fireEvent.click(await view.findByRole("button", { name: "Check again" }));
      const status = await view.findByRole("status");
      expect(status).toHaveTextContent(/tried the sandbox service/i);
      expect(status).toHaveTextContent(
        formatExactTime(new Date(now).toISOString()),
      );
      expect(status).toHaveTextContent("HTTP 503");
      expect(status).toHaveTextContent(message);
      expect(status).toHaveTextContent(/ask your deployment admin/i);
      if (reason) expect(status).not.toHaveTextContent(/the cause is unknown/i);
    },
  );

  it("says what a check found, when it finished and what to do next", async () => {
    const now = Date.UTC(2026, 10, 27, 14, 32, 5);
    vi.spyOn(Date, "now").mockReturnValue(now);
    const caps = refused("size", { deploymentOnly: true });
    const { drawer } = open(caps, {
      onCheckAgain: vi.fn().mockResolvedValue({
        isSuccess: true,
        data: { caps },
        settingsResult: { isSuccess: true, data: settingsView({ caps }) },
      }),
    });
    fireEvent.click(
      await within(drawer).findByRole("button", { name: "Check again" }),
    );
    const status = await within(drawer).findByRole("status");
    expect(status).toHaveTextContent(/checked the sandbox service/i);
    expect(status).toHaveTextContent(
      formatExactTime(new Date(now).toISOString()),
    );
    expect(status).toHaveTextContent(/can't fit the sizes offered here/i);
    expect(status).toHaveTextContent(/ask your deployment admin/i);
    expect(status).toHaveAttribute("aria-live", "polite");
    expect(status.querySelector("[aria-hidden='true']")).toBeInTheDocument();
  });
});
