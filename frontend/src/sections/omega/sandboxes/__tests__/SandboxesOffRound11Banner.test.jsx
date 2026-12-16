import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { formatCheckedAt } from "../lib/offStateCopy";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ user: { organization_role: "Member" }, role: null }),
  useSafeAuthContext: () => ({
    user: { organization_role: "Member" },
    role: null,
  }),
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
const RESULT = "sandbox-refusal-check-result";
const COPY = "Copy request for your deployment admin";
const CHECK_TIME = Date.UTC(2026, 10, 27, 14, 32, 5);
const checkedAt = formatCheckedAt(CHECK_TIME);
const readError = (fields) =>
  Object.assign(new Error("Private server response"), fields);

const capacity =
  "This size needs 4 GB of memory, but the sandbox host has 3.8 GB.";

function sizeCaps({ reason, canEdit = false, alternative = false } = {}) {
  return {
    ...CAPS_V2,
    settings: { canEdit },
    sizes: CAPS_V2.sizes.map((item) => ({
      ...item,
      available: false,
      refusedBy: alternative && item.id === "small" ? "workspace" : "host",
    })),
    createRefusal: {
      field: "size",
      code: "sandboxes_unavailable",
      reason: reason ?? "No size can run.",
    },
  };
}

function memberApi(caps = sizeCaps()) {
  return fakeApi({
    list: vi.fn().mockResolvedValue({ sandboxes: [], caps }),
    settings: vi
      .fn()
      .mockRejectedValue(readError({ status: 403, code: "role_forbidden" })),
  });
}

async function renderBanner(api) {
  renderSandboxes(<SandboxesListPage />, { api });
  const banner = within(await screen.findByTestId("sandboxes-create-refusal"));
  await banner.findByRole("button", { name: COPY });
  return banner;
}

function check(banner) {
  fireEvent.click(banner.getByRole("button", { name: "Check again" }));
  return banner.findByTestId(RESULT);
}

afterEach(() => vi.restoreAllMocks());

describe("R11 list refusal banner", () => {
  it("shows an absolute check time and a confirmed refusal when a member cannot read Sandbox settings", async () => {
    vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
    const banner = await renderBanner(memberApi());
    const result = within(await check(banner));
    expect(banner.getByTestId(RESULT)).toHaveAttribute("role", "status");
    expect(result.getByText("Creation is still blocked")).toBeVisible();
    expect(
      result.getByText(`Checked this deployment's sizes on ${checkedAt}.`),
    ).toBeVisible();
    expect(
      result.getByText("None of this workspace's sizes can run here."),
    ).toBeVisible();
    expect(
      result.getByText("Share this result with your deployment admin."),
    ).toBeVisible();
    expect(result.queryByText(/checked just now/i)).not.toBeInTheDocument();
  });

  it("names the same recipient on the copy action, exact preview, and confirmation", async () => {
    const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    try {
      const banner = await renderBanner(memberApi());
      const preview = within(
        banner.getByRole("group", { name: "Request preview" }),
      );
      expect(preview.getByText("For: your deployment admin")).toBeVisible();
      const message = preview.getByText(/Could you check which sandbox sizes/);
      expect(message).toHaveTextContent("our Acme Labs workspace");
      expect(writeText).not.toHaveBeenCalled();
      fireEvent.click(banner.getByRole("button", { name: COPY }));
      expect(
        await screen.findByText(
          "Request copied. Paste it to your deployment admin.",
        ),
      ).toBeVisible();
      expect(writeText).toHaveBeenCalledExactlyOnceWith(message.textContent);
    } finally {
      if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  it("keeps both measured capacities in the banner, deployment request, and check", async () => {
    const banner = await renderBanner(
      memberApi(
        sizeCaps({
          reason:
            "No size can run. This size needs 4 GB of memory, but the container host has 3.8 GB. An operator can inspect the container host.",
        }),
      ),
    );
    expect.soft(banner.queryByText(capacity)).toBeVisible();
    expect
      .soft(banner.getByRole("group", { name: "Request preview" }))
      .toHaveTextContent(capacity);
    expect.soft(await check(banner)).toHaveTextContent(capacity);
    expect(
      screen.getByTestId("sandboxes-create-refusal"),
    ).not.toHaveTextContent(/container host|operator/i);
  });

  it.each([
    [
      "HTTP 400",
      readError({ status: 400 }),
      "Tried the sandbox service",
      "The service returned HTTP 400. The cause is unknown.",
      "Ask your deployment admin to check the sandbox service.",
    ],
    [
      "HTTP 500",
      readError({ status: 500 }),
      "Tried the sandbox service",
      "The service returned HTTP 500. The cause is unknown.",
      "Ask your deployment admin to check the sandbox service.",
    ],
    [
      "HTTP 504",
      readError({ status: 504 }),
      "Tried the sandbox service",
      "The sandbox service took too long to answer (HTTP 504).",
      "Try again in a moment.",
    ],
    [
      "a timeout without a response",
      new DOMException("Private server response", "TimeoutError"),
      "Tried the sandbox service",
      "The check timed out before the sandbox service answered.",
      "Try again in a moment.",
    ],
    [
      "a network failure",
      readError({ code: "network_error" }),
      "Tried the sandbox service",
      "Your browser couldn't reach the server, so nothing was checked.",
      "Check your connection, then try again.",
    ],
    [
      "an Omega session exchange refusal",
      readError({ status: 403, code: "session_exchange_refused" }),
      "Tried to start an Omega session",
      "The Omega session exchange refused access (HTTP 403), so the sandbox check couldn’t start.",
      "Ask your workspace admin to check your Omega access.",
    ],
  ])(
    "reports %s without confirming the cached refusal",
    async (_, error, attempt, cause, next) => {
      vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
      const api = memberApi();
      const banner = await renderBanner(api);
      expect(await check(banner)).toHaveTextContent(
        "Creation is still blocked",
      );
      api.list.mockRejectedValue(error);

      const result = within(await check(banner));
      expect(result.getByText("Couldn't confirm availability")).toBeVisible();
      expect(result.getByText(`${attempt} on ${checkedAt}.`)).toBeVisible();
      expect(result.getByText(cause)).toBeVisible();
      expect(result.getByText(next)).toBeVisible();
      expect(
        result.queryByText("Creation is still blocked"),
      ).not.toBeInTheDocument();
      expect(
        result.queryByText(/private server response/i),
      ).not.toBeInTheDocument();
      expect(banner.getByRole("button", { name: "Check again" })).toBeEnabled();
    },
  );

  it("reports a Sandbox settings failure even if the list fallback offers a workspace fix", async () => {
    vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
    const caps = sizeCaps({ canEdit: true, alternative: true });
    const view = settingsView({
      caps,
      settings: { sizes: ["xl"] },
      operator: { sizes: ["xl"] },
    });
    const api = fakeApi({
      list: vi.fn().mockResolvedValue({ sandboxes: [], caps }),
      settings: vi.fn().mockResolvedValue(view),
    });
    const banner = await renderBanner(api);
    await banner.findByText("Only your deployment admin can make XL available");
    api.settings.mockRejectedValue(readError({ status: 504 }));

    const result = within(await check(banner));
    await waitFor(() => expect(api.list).toHaveBeenCalledTimes(2));
    expect(result.getByText("Couldn't confirm availability")).toBeVisible();
    expect(
      result.getByText(`Tried to read Sandbox settings on ${checkedAt}.`),
    ).toBeVisible();
    expect(
      result.getByText("Sandbox settings took too long to answer (HTTP 504)."),
    ).toBeVisible();
    expect(result.getByText("Try again in a moment.")).toBeVisible();
    expect(
      banner.getByRole("button", { name: "Open sandbox settings" }),
    ).toBeVisible();
  });
});
