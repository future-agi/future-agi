import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  CAPS_V2,
  fakeApi,
  renderSandboxes,
  sandboxView,
  settingsView,
} from "./helpers";
import { session } from "./session-mock";

const reader = { user: { organization_role: "Owner" }, role: null };
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

function fixture(
  field,
  {
    alternative = false,
    member = false,
    sandboxes = [],
    max = 10,
    reason,
  } = {},
) {
  const key = field === "size" ? "sizes" : "templates";
  const bad = field === "size" ? "xl" : "python-data";
  const good = field === "size" ? "small" : "base";
  const items = CAPS_V2[key]
    .filter(({ id }) => id === bad || (alternative && id === good))
    .map((item) =>
      item.id === bad
        ? {
            ...item,
            available: false,
            refusedBy: "host",
            reason:
              field === "template"
                ? "Its image is larger than this deployment allows."
                : "This size needs more memory than the container host has.",
          }
        : { ...item, available: false, refusedBy: "workspace" },
    );
  const caps = {
    ...CAPS_V2,
    [key]: items,
    maxActiveSandboxes: max,
    createRefusal: {
      field,
      code: "sandboxes_unavailable",
      reason: reason ?? `No ${field} can run.`,
    },
    settings: { canEdit: !member },
  };
  if (member) reader.user = { organization_role: "Member" };
  const api = fakeApi({
    list: vi.fn(async () => ({ sandboxes, caps })),
    settings: vi.fn(async () =>
      settingsView({ caps, canEdit: !member, settings: { [key]: [bad] } }),
    ),
  });
  return api;
}

const copyLabel = "Copy request for your deployment admin";
const copyToast = "Request copied. Paste it to your deployment admin.";
const listBanner = () => screen.findByTestId("sandboxes-create-refusal");
const settingsBanner = () => screen.findByTestId("sandbox-settings-refusal");
const title = (banner) => banner.querySelector(".MuiAlertTitle-root");

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  reader.user = { organization_role: "Owner" };
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: vi.fn(async () => undefined) },
    configurable: true,
  });
});

describe("R10 refusal banners", () => {
  it("names Small on Settings and on the list", async () => {
    const api = fixture("size", { alternative: true });
    const page = renderSandboxes(<SandboxSettingsPage />, { api });
    expect(await settingsBanner()).toHaveTextContent(
      "Small can run here. Offer it below.",
    );
    page.unmount();
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await listBanner();
    expect(
      await within(banner).findByText(/Small can run here/),
    ).toHaveTextContent("Offer it in Sandbox settings.");
  });

  it("names Base as the Settings fix for the refused template", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: fixture("template", { alternative: true }),
    });
    expect(await settingsBanner()).toHaveTextContent(
      "Base can run here. Offer it below.",
    );
  });

  it("leaves row reasons on the card rather than repeating them in the Settings banner", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: fixture("size", { alternative: true }),
    });
    expect(await settingsBanner()).not.toHaveTextContent(
      /Too big for the machines/,
    );
    expect(screen.getByTestId("settings-sizes")).toHaveTextContent(
      /Too big for the machines/,
    );
  });

  it("omits the Sizes jump when the card is immediately below the banner", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: fixture("size", { alternative: true }),
    });
    expect(
      within(await settingsBanner()).queryByRole("button", {
        name: "Go to Sizes",
      }),
    ).not.toBeInTheDocument();
  });

  it("introduces the member's deployment admin and previews exactly what will be copied", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fixture("size", { member: true }),
    });
    const banner = within(await listBanner());
    expect(
      await banner.findByText(
        /the person who runs Future AGI for your organization, often your IT or platform team/,
      ),
    ).toBeVisible();
    const preview = banner.getByRole("group", { name: "Request preview" });
    expect(preview).toHaveTextContent("For: your deployment admin");
    const message = within(preview).getByText(
      /Could you fix what prevents the XL sandbox size/,
    );
    expect(message).toHaveTextContent("our Acme Labs workspace");
    expect(message).toHaveTextContent(
      "Too big for the machines this deployment runs sandboxes on.",
    );
    expect(navigator.clipboard.writeText).not.toHaveBeenCalled();
    fireEvent.click(banner.getByRole("button", { name: copyLabel }));
    expect(await screen.findByText(copyToast)).toBeVisible();
    expect(navigator.clipboard.writeText).toHaveBeenCalledExactlyOnceWith(
      message.textContent,
    );
  });

  it("lets a member check the refusal again without opening Settings", async () => {
    const api = fixture("size", { member: true });
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = within(await listBanner());
    fireEvent.click(await banner.findByRole("button", { name: "Check again" }));
    await waitFor(() => expect(api.list).toHaveBeenCalledTimes(2));
    expect(
      banner.queryByRole("button", { name: "Open sandbox settings" }),
    ).not.toBeInTheDocument();
  });

  it("makes copy primary, Check again secondary, and Learn more a quiet link", async () => {
    renderSandboxes(<SandboxesListPage />, { api: fixture("template") });
    const banner = within(await listBanner());
    expect(
      await banner.findByRole("button", { name: /Copy request/ }),
    ).toHaveClass("MuiButton-contained");
    expect(banner.getByRole("button", { name: "Check again" })).toHaveClass(
      "MuiButton-outlined",
    );
    expect(banner.getByRole("link", { name: "Learn more" })).not.toHaveClass(
      "MuiButton-outlined",
    );
  });

  it("makes Sandbox settings the primary action when a workspace admin can fix it", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fixture("template", { alternative: true }),
    });
    const banner = within(await listBanner());
    expect(
      await banner.findByRole("button", { name: "Open sandbox settings" }),
    ).toHaveClass("MuiButton-contained");
    expect(
      banner.queryByRole("button", { name: /Copy request/ }),
    ).not.toBeInTheDocument();
  });

  it("caps the banner copy at a readable width", async () => {
    renderSandboxes(<SandboxSettingsPage />, { api: fixture("template") });
    const banner = await settingsBanner();
    const message = within(banner).getByText(/^New sandboxes can't be created/);
    expect(getComputedStyle(message).maxWidth).toBe("70ch");
  });

  it("distinguishes a deployment-only template refusal and does not repeat the heading in its body", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fixture("template", {
        reason:
          "No template can run. Python data can't run on this deployment.",
      }),
    });
    const banner = await listBanner();
    await waitFor(() =>
      expect(title(banner)).toHaveTextContent(
        "Only your deployment admin can make Python data available",
      ),
    );
    expect(title(banner).nextElementSibling).not.toHaveTextContent(
      title(banner).textContent,
    );
    expect(banner).not.toHaveTextContent("No template can run.");
  });

  it("reports the failed check with a time zone, a cause and a next step below the actions", async () => {
    renderSandboxes(<SandboxesListPage />, { api: fixture("template") });
    const banner = within(await listBanner());
    fireEvent.click(await banner.findByRole("button", { name: "Check again" }));
    const result = await banner.findByTestId("sandbox-refusal-check-result");
    expect(result).toHaveAttribute("role", "status");
    expect(result.querySelector('[aria-hidden="true"]')).not.toBeNull();
    expect(result).toHaveTextContent(
      /Checked this deployment's templates on .* at \d{2}:\d{2}:\d{2}(?:\.\d{3})? .+\./,
    );
    expect(result).toHaveTextContent(
      "Python data: Its image is larger than this deployment allows.",
    );
    expect(result).toHaveTextContent("Check the template setup if that's you");
  });
});

describe("R10 refusal entry point", () => {
  it("keeps New sandbox disabled on an empty list and opens no drawer", async () => {
    renderSandboxes(<SandboxesListPage />, { api: fixture("size") });
    const button = within(
      await screen.findByTestId("sandboxes-empty"),
    ).getByRole("button", { name: "New sandbox" });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(
      screen.queryByTestId("create-sandbox-drawer"),
    ).not.toBeInTheDocument();
  });

  it("keeps New sandbox secondary when the list banner already has a primary action", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fixture("size", { sandboxes: [sandboxView()] }),
    });
    expect(await screen.findByTestId("new-sandbox")).toHaveClass(
      "MuiButton-outlined",
    );
  });

  it("keeps New sandbox disabled at the running cap and explains the limit", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fixture("size", {
        sandboxes: [sandboxView({ state: "active" })],
        max: 1,
      }),
    });
    const button = await screen.findByTestId("new-sandbox");
    expect(button).toBeDisabled();
    expect(button).toHaveAccessibleDescription(
      /at its limit of 1 running sandbox/,
    );
    expect(
      screen.queryByTestId("create-sandbox-drawer"),
    ).not.toBeInTheDocument();
  });
});
