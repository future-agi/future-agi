import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { sandboxKeys } from "../api/queries";
import { formatExactTime } from "../lib/format";
import { formatCheckedAt } from "../lib/offStateCopy";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ user: { organization_role: "Owner" }, role: null }),
  useSafeAuthContext: () => ({
    user: { organization_role: "Owner" },
    role: null,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");

const RESULT = "sandbox-refusal-check-result";
const COPY = "Copy request for your deployment admin";
const MISSING_IMAGE = "This template's image is missing on this deployment.";
const IMAGE_LIMIT = "Its image is larger than this deployment allows.";

function refused({
  field = "template",
  reason = `No ${field} can run.`,
  itemReason = IMAGE_LIMIT,
  canEdit = true,
  alternative = false,
} = {}) {
  const key = field === "template" ? "templates" : "sizes";
  const id = field === "template" ? "python-data" : "xl";
  const good = field === "template" ? "base" : "small";
  return settingsView({
    caps: {
      ...CAPS_V2,
      [key]: CAPS_V2[key]
        .filter((item) => item.id === id || (alternative && item.id === good))
        .map((item) =>
          item.id === good
            ? { ...item, available: false, refusedBy: "workspace" }
            : {
                ...item,
                available: false,
                refusedBy: "host",
                reason: itemReason,
              },
        ),
      settings: { canEdit },
      createRefusal: { field, code: "sandboxes_unavailable", reason },
    },
    canEdit,
    settings: { [key]: [id] },
  });
}

const listOf = (view) => ({ sandboxes: [], caps: view.caps });
const getBanner = () => screen.findByTestId("sandboxes-create-refusal");
const check = (banner) =>
  fireEvent.click(within(banner).getByRole("button", { name: "Check again" }));

function deferred() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

describe("R11 list refusal checks", () => {
  it("does not time cached data when a background read supersedes the pending check", async () => {
    const initial = refused();
    const changed = refused({
      reason: "No offered template can run.",
      itemReason: "Its image format isn't supported here.",
    });
    const manual = deferred();
    const poll = deferred();
    const settings = deferred();
    const api = fakeApi({
      list: vi
        .fn()
        .mockResolvedValueOnce(listOf(initial))
        .mockImplementationOnce(({ signal }) => {
          // TanStack cancels the observer first; the replacement cannot send
          // until the actual transport honors that abort and drains.
          const aborted = new Promise((_, reject) => {
            const onAbort = () => reject(signal.reason);
            if (signal.aborted) onAbort();
            else signal.addEventListener("abort", onAbort, { once: true });
          });
          return Promise.race([manual.promise, aborted]);
        })
        .mockReturnValueOnce(poll.promise)
        .mockResolvedValue(listOf(changed)),
      settings: vi
        .fn()
        .mockResolvedValueOnce(initial)
        .mockReturnValueOnce(settings.promise)
        .mockResolvedValue(changed),
    });
    const { queryClient } = renderSandboxes(<SandboxesListPage />, { api });
    const banner = await getBanner();
    await within(banner).findByText(IMAGE_LIMIT);
    check(banner);
    await waitFor(() => expect(api.list).toHaveBeenCalledTimes(2));

    // The background refresh replaces the list request while Settings is pending.
    // This act lets the aborted transport drain before counting the replacement GET.
    let refresh;
    await act(async () => {
      refresh = queryClient.refetchQueries({
        queryKey: sandboxKeys.list("ws-a"),
      });
      settings.resolve(initial);
    });
    expect(api.list).toHaveBeenCalledTimes(3);
    expect(
      await within(banner).findByRole("button", { name: "Check again" }),
    ).toBeEnabled();
    expect(within(banner).queryByTestId(RESULT)).not.toBeInTheDocument();

    await act(async () => {
      manual.resolve(listOf(initial));
      poll.resolve(listOf(changed));
      await refresh;
      await queryClient.refetchQueries({
        queryKey: sandboxKeys.settings("ws-a"),
      });
    });
    await within(banner).findByText("Its image format isn't supported here.");
    expect(within(banner).queryByTestId(RESULT)).not.toBeInTheDocument();
    check(banner);
    expect(await within(banner).findByTestId(RESULT)).toHaveTextContent(
      "Its image format isn't supported here.",
    );
  });

  it("shows the missing template image in the banner and timed check without host instructions", async () => {
    const view = refused({
      itemReason:
        "This template's image is not on the container host yet. An operator builds it with deploy/sandbox-images/build.mjs.",
    });
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => listOf(view)),
        settings: vi.fn(async () => view),
      }),
    });
    const banner = await getBanner();
    expect(await within(banner).findByText(MISSING_IMAGE)).toBeVisible();
    check(banner);
    const result = await within(banner).findByTestId(RESULT);
    expect(result).toHaveTextContent(MISSING_IMAGE);
    expect(banner).not.toHaveTextContent(
      /container host|operator|build\.mjs|yet/,
    );
  });

  it("does not discard a cause in the same sentence as the refusal heading", async () => {
    const reason =
      "No template can run because all offered images exceed the deployment's image size limit.";
    const view = refused({ reason, canEdit: false });
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => listOf(view)),
        settings: vi.fn(forbiddenSettings),
      }),
    });
    const banner = await getBanner();
    expect(within(banner).getByText(reason)).toBeVisible();
    check(banner);
    expect(await within(banner).findByTestId(RESULT)).toHaveTextContent(reason);
  });
});

describe("R11 blocked drawer entry", () => {
  it.each([
    ["size", true, "Open sandbox settings"],
    ["template", false, COPY],
  ])(
    "keeps one primary action when inspecting a %s refusal after a valid open",
    async (field, alternative, action) => {
      const view = refused({ field, alternative });
      const { queryClient } = renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({
          list: vi
            .fn()
            .mockResolvedValueOnce(listOf({ caps: CAPS_V2 }))
            .mockResolvedValue(listOf(view)),
          settings: vi.fn(async () => view),
        }),
      });
      const open = await screen.findByRole("button", { name: "New sandbox" });
      expect(open).toBeEnabled();
      fireEvent.click(open);
      expect(await screen.findByTestId("create-name")).toBeVisible();
      await act(async () => {
        await queryClient.refetchQueries({
          queryKey: sandboxKeys.list("ws-a"),
        });
      });
      const drawer = await screen.findByRole("dialog", { name: "New sandbox" });
      const banner = await getBanner();
      const bannerAction = await within(banner).findByRole("button", {
        name: action,
        hidden: true,
      });
      expect(open).toHaveClass("MuiButton-outlined");
      expect(
        within(drawer).getByRole("button", { name: "Launch Sandbox" }),
      ).toBeDisabled();
      expect(
        within(drawer).queryByTestId("sandboxes-create-refusal"),
      ).not.toBeInTheDocument();
      expect(
        within(drawer).getByRole("heading", { name: "Creation is blocked" }),
      ).toBeVisible();
      const drawerAction = within(drawer).getByRole("button", { name: action });
      expect(screen.getByRole("button", { name: action })).toBe(drawerAction);
      expect(drawerAction).toHaveClass("MuiButton-contained");
      expect(bannerAction).not.toHaveClass("MuiButton-contained");
      fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
      expect(drawerAction).not.toHaveClass("MuiButton-contained");
      expect(bannerAction).toHaveClass("MuiButton-contained");
    },
  );
});

const UNSUPPORTED_IMAGE = "Its image format isn't supported here.";
const NO_IMAGES =
  "None of the templates or images this workspace offers can be used on this deployment.";
const CHECK_TIME = Date.UTC(2026, 10, 27, 14, 32, 5);

const forbiddenSettings = () =>
  Promise.reject(Object.assign(new Error("Forbidden"), { status: 403 }));

describe("R11 refusal evidence", () => {
  it("times the new reason discovered by the first check", async () => {
    const initial = refused();
    const changed = refused({ itemReason: UNSUPPORTED_IMAGE });
    const clock = vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
    try {
      const api = fakeApi({
        list: vi.fn(async () => listOf(initial)),
        settings: vi
          .fn()
          .mockResolvedValueOnce(initial)
          .mockResolvedValue(changed),
      });
      renderSandboxes(<SandboxesListPage />, { api });
      const banner = await getBanner();
      await within(banner).findByText(IMAGE_LIMIT);
      check(banner);
      await within(banner).findByText(UNSUPPORTED_IMAGE);
      const result = await within(banner).findByTestId(RESULT);
      expect(result).toHaveTextContent(UNSUPPORTED_IMAGE);
      expect(result).toHaveTextContent(formatCheckedAt(new Date(CHECK_TIME)));
      expect(result).not.toHaveTextContent(IMAGE_LIMIT);
      expect(api.list).toHaveBeenCalledTimes(2);
    } finally {
      clock.mockRestore();
    }
  });

  it("keeps the measured size mismatch when Settings is forbidden", async () => {
    const capacity = "has 3.8 GB of memory; this size needs 4 GB.";
    const view = refused({
      field: "size",
      reason: `No size can run. The container host ${capacity}`,
      canEdit: false,
    });
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => listOf(view)),
        settings: vi.fn(forbiddenSettings),
      }),
    });
    const banner = await getBanner();
    expect(banner).toHaveTextContent(capacity);
    expect(banner).not.toHaveTextContent(/container host/i);
    check(banner);
    const result = await within(banner).findByTestId(RESULT);
    expect(result).toHaveTextContent(capacity);
    expect(result).not.toHaveTextContent(/container host/i);
  });

  it("keeps a drawer check attached to what it found after a background refresh after a valid open", async () => {
    const sizeLimit =
      "Too big for the machines this deployment runs sandboxes on.";
    let current = refused({ field: "size", itemReason: sizeLimit });
    const clock = vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
    try {
      const { queryClient } = renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({
          list: vi
            .fn(async () => listOf(current))
            .mockResolvedValueOnce(listOf({ caps: CAPS_V2 })),
          settings: vi.fn(async () => current),
        }),
      });
      fireEvent.click(
        await screen.findByRole("button", { name: "New sandbox" }),
      );
      expect(await screen.findByTestId("create-name")).toBeVisible();
      await act(async () => {
        await queryClient.refetchQueries({
          queryKey: sandboxKeys.list("ws-a"),
        });
      });
      const drawer = await screen.findByRole("dialog", { name: "New sandbox" });
      const banner = await getBanner();
      await within(banner).findByText(sizeLimit);
      check(drawer);
      const status = await within(drawer).findByRole("status");
      expect(status).toHaveTextContent(sizeLimit);
      const original = status.textContent;
      expect(original).toContain(
        formatExactTime(new Date(CHECK_TIME).toISOString()),
      );

      current = refused({ itemReason: UNSUPPORTED_IMAGE });
      clock.mockReturnValue(CHECK_TIME + 60_000);
      await act(async () => {
        await Promise.all([
          queryClient.refetchQueries({ queryKey: sandboxKeys.list("ws-a") }),
          queryClient.refetchQueries({
            queryKey: sandboxKeys.settings("ws-a"),
          }),
        ]);
      });
      await within(drawer).findByText(
        /^This workspace offers Python data.*image format/,
      );
      expect(within(drawer).getByRole("status").textContent).toBe(original);

      check(drawer);
      const updated = await within(drawer).findByRole("status");
      expect(updated).toHaveTextContent(UNSUPPORTED_IMAGE);
      expect(updated).toHaveTextContent(
        formatExactTime(new Date(CHECK_TIME + 60_000).toISOString()),
      );
      expect(updated).not.toHaveTextContent(sizeLimit);
    } finally {
      clock.mockRestore();
    }
  });

  it("previews and copies the confirmed missing image with an action for the recipient", async () => {
    const view = refused({
      itemReason:
        "This template's image is not on the container host yet. An operator builds it with deploy/sandbox-images/build.mjs.",
    });
    const original = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    try {
      renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({
          list: vi.fn(async () => listOf(view)),
          settings: vi.fn(async () => view),
        }),
      });
      const banner = await getBanner();
      await within(banner).findByText(MISSING_IMAGE);
      const preview = within(banner).getByRole("group", {
        name: "Request preview",
      });
      expect(preview).toHaveTextContent("For: your deployment admin");
      const text = within(preview).getByText(/Could you/).textContent;
      expect(text).toContain(MISSING_IMAGE);
      expect(text).toContain("Python data");
      expect(text).not.toMatch(/check why|container host|build\.mjs/i);
      fireEvent.click(within(banner).getByRole("button", { name: COPY }));
      await waitFor(() =>
        expect(writeText).toHaveBeenCalledExactlyOnceWith(text),
      );
    } finally {
      if (original) Object.defineProperty(navigator, "clipboard", original);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  it("does not repeat a heading about templates and images as the reason", async () => {
    const view = refused({ reason: NO_IMAGES, canEdit: false });
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => listOf(view)),
        settings: vi.fn(forbiddenSettings),
      }),
    });
    const banner = await getBanner();
    expect(within(banner).getByRole("heading")).toHaveTextContent(
      /No template can run/i,
    );
    expect(banner).not.toHaveTextContent(NO_IMAGES);
  });
});
