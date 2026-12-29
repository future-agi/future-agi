import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { sandboxKeys } from "../api/queries";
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
const BANNER = "sandboxes-create-refusal";
const RESULT = "sandbox-refusal-check-result";
const CHECK = "Check again";
const DEPLOYMENT_COPY = "Copy request for your deployment admin";
const WORKSPACE_COPY = "Copy request for your workspace admin";
const CHECK_TIME = Date.UTC(2026, 10, 27, 14, 32, 5);
const checkedAt = formatCheckedAt(CHECK_TIME);
const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
const writeText = vi.fn();

const readError = (status) =>
  Object.assign(new Error("Private server response"), { status });

function listData({ canEdit = false, alternative = false, reason } = {}) {
  const sizes = CAPS_V2.sizes.map((size) => ({
    ...size,
    available: false,
    refusedBy: alternative && size.id === "small" ? "workspace" : "host",
  }));
  return {
    sandboxes: [],
    caps: {
      ...CAPS_V2,
      settings: { canEdit },
      sizes,
      createRefusal: {
        field: "size",
        code: "sandboxes_unavailable",
        reason: reason ?? "No size can run.",
      },
    },
  };
}

function ownerReads({ alternative = false } = {}) {
  const list = listData({ canEdit: true, alternative });
  const settings = settingsView({
    caps: list.caps,
    settings: { sizes: ["xl"] },
    operator: { sizes: alternative ? ["small", "xl"] : ["xl"] },
  });
  return { list, settings };
}

function memberApi(data) {
  return fakeApi({
    list: vi.fn().mockResolvedValue(data),
    settings: vi.fn().mockRejectedValue(readError(403)),
  });
}

function previewText(banner, recipient) {
  const preview = within(
    banner.getByRole("group", { name: "Request preview" }),
  );
  expect(preview.getByText(`For: ${recipient}`)).toBeVisible();
  return preview.getByText(/Could you/);
}

beforeEach(() => {
  vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
  writeText.mockReset().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
});

describe("R11 refusal banner re-check and requests", () => {
  it("keeps the timed result when a confirmed refusal becomes fixable in Sandbox settings", async () => {
    const initial = ownerReads();
    const updated = ownerReads({ alternative: true });
    const api = fakeApi({
      list: vi
        .fn()
        .mockResolvedValueOnce(initial.list)
        .mockResolvedValue(updated.list),
      settings: vi
        .fn()
        .mockResolvedValueOnce(initial.settings)
        .mockResolvedValue(updated.settings),
    });
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = within(await screen.findByTestId(BANNER));
    await banner.findByText("Only your deployment admin can make XL available");
    fireEvent.click(banner.getByRole("button", { name: CHECK }));

    const settings = await banner.findByRole("button", {
      name: "Open sandbox settings",
    });
    expect(settings).toHaveClass("MuiButton-contained");
    expect(
      banner.queryByRole("button", { name: DEPLOYMENT_COPY }),
    ).not.toBeInTheDocument();
    const result = await banner.findByTestId(RESULT);
    expect(result).toHaveTextContent("Creation is still blocked");
    expect(result).toHaveTextContent(checkedAt);
    expect(result).toHaveTextContent("XL");
    expect(result).toHaveTextContent("Offer it in Sandbox settings.");
    expect(result).not.toHaveTextContent("your deployment admin");
  });

  it("lets a member preview and copy a specific workspace admin request after Settings is denied", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: memberApi(listData({ alternative: true })),
    });
    const banner = within(await screen.findByTestId(BANNER));
    await banner.findByText(/Small can run here\. Ask your workspace admin/);
    const button = await banner.findByRole("button", { name: WORKSPACE_COPY });
    expect(button).toHaveClass("MuiButton-contained");
    expect(
      banner.queryByRole("button", { name: "Open sandbox settings" }),
    ).not.toBeInTheDocument();
    expect(
      banner.queryByRole("button", { name: DEPLOYMENT_COPY }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New sandbox" })).not.toHaveClass(
      "MuiButton-contained",
    );
    const message = previewText(banner, "your workspace admin");
    expect(message).toHaveTextContent("Acme Labs");
    expect(message).toHaveTextContent(/offer Small in Sandbox settings/i);
    expect(message).toHaveTextContent(
      /current sizes can’t run|current sizes can't run/i,
    );
    expect(writeText).not.toHaveBeenCalled();
    fireEvent.click(button);
    expect(
      await screen.findByText(
        "Request copied. Paste it to your workspace admin.",
      ),
    ).toBeVisible();
    expect(writeText).toHaveBeenCalledExactlyOnceWith(message.textContent);
  });

  it.each([
    [
      "a capacity finding that ends by naming the host",
      "No size can run. This size needs 4 GB of memory, but only 3.8 GB is available on the container host.",
      "This size needs 4 GB of memory, but only 3.8 GB is available on the sandbox host.",
    ],
    [
      "a capacity finding followed by an internal trace",
      "This size needs 4 GB of memory, but the container host has 3.8 GB; internal allocator trace: reconcile-42.",
      "This size needs 4 GB of memory, but the sandbox host has 3.8 GB.",
    ],
  ])(
    "shares only the confirmed measurements for %s",
    async (_, reason, capacity) => {
      renderSandboxes(<SandboxesListPage />, {
        api: memberApi(listData({ reason })),
      });
      const node = await screen.findByTestId(BANNER);
      const banner = within(node);
      const copy = await banner.findByRole("button", { name: DEPLOYMENT_COPY });
      const message = previewText(banner, "your deployment admin");
      const privateText = /container host|allocator trace|reconcile-42/i;
      expect.soft(banner.queryByText(capacity)).toBeVisible();
      expect.soft(message).toHaveTextContent(capacity);
      expect.soft(node).not.toHaveTextContent(privateText);
      fireEvent.click(copy);
      await waitFor(() =>
        expect(writeText).toHaveBeenCalledExactlyOnceWith(message.textContent),
      );
      expect.soft(writeText.mock.calls[0][0]).toContain(capacity);
      expect.soft(writeText.mock.calls[0][0]).not.toMatch(privateText);
      fireEvent.click(banner.getByRole("button", { name: CHECK }));
      const result = await banner.findByTestId(RESULT);
      expect.soft(result).toHaveTextContent(capacity);
      expect(result).not.toHaveTextContent(privateText);
    },
  );

  it("reports a confirmed list timeout even if a separate refresh cancels the Settings read", async () => {
    const initial = ownerReads();
    let rejectList;
    const pendingList = new Promise((_, reject) => {
      rejectList = reject;
    });
    const api = fakeApi({
      list: vi
        .fn()
        .mockResolvedValueOnce(initial.list)
        .mockReturnValueOnce(pendingList),
      settings: vi
        .fn()
        .mockResolvedValueOnce(initial.settings)
        .mockReturnValueOnce(new Promise(() => {}))
        .mockResolvedValue(initial.settings),
    });
    const { queryClient } = renderSandboxes(<SandboxesListPage />, { api });
    const banner = within(await screen.findByTestId(BANNER));
    await banner.findByText("Only your deployment admin can make XL available");
    fireEvent.click(banner.getByRole("button", { name: CHECK }));
    await waitFor(() => {
      expect(api.settings).toHaveBeenCalledTimes(2);
      expect(api.list).toHaveBeenCalledTimes(2);
    });
    await act(async () => {
      await queryClient.refetchQueries({
        queryKey: sandboxKeys.settings("ws-a"),
      });
      rejectList(readError(504));
    });

    expect(api.settings).toHaveBeenCalledTimes(3);
    await waitFor(() =>
      expect(banner.getByRole("button", { name: CHECK })).toBeEnabled(),
    );
    const result = await banner.findByTestId(RESULT);
    expect(result).toHaveTextContent("Couldn't confirm availability");
    expect(result).toHaveTextContent(
      `Tried the sandbox service on ${checkedAt}.`,
    );
    expect(result).toHaveTextContent(
      "The sandbox service took too long to answer (HTTP 504).",
    );
    expect(result).toHaveTextContent("Try again in a moment.");
  });
});
