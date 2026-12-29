import React from "react";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { OmegaError } from "src/sections/omega/shared/omegaStates";
import { createAssertionMinter } from "src/sections/omega/shared/sessionAssertion";

import { sandboxKeys } from "../api/queries";
import { createSandboxesApi } from "../api/sandboxesApi";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import { formatExactTime } from "../lib/format";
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

const CHECK_TIME = Date.UTC(2026, 10, 27, 14, 32, 5);
const checkedAt = formatExactTime(new Date(CHECK_TIME).toISOString());
const SETTINGS_COPY = "Copy request for your deployment admin";
const MISSING_IMAGE = "This template's image is missing on this deployment.";

afterEach(() => vi.restoreAllMocks());

function onlyPythonOffered() {
  const template = (id) => CAPS_V2.templates.find((item) => item.id === id);
  return {
    ...CAPS_V2,
    images: [],
    sizes: CAPS_V2.sizes.map((item) =>
      item.id === "small"
        ? item
        : { ...item, available: false, refusedBy: "host" },
    ),
    templates: [
      {
        ...template("python-data"),
        available: false,
        refusedBy: "host",
        reason: "This template's image is not on the container host yet.",
      },
      { ...template("browser"), available: false, refusedBy: "workspace" },
    ],
    createRefusal: { field: "template", reason: "No template can run." },
    settings: { canEdit: false },
  };
}

const sizeRefusal = {
  ...CAPS_V2,
  sizes: CAPS_V2.sizes.map((item) => ({
    ...item,
    available: false,
    refusedBy: "host",
  })),
  createRefusal: { field: "size", reason: "No size can run." },
};

function renderDrawer(caps, { settings, onCheckAgain }) {
  renderSandboxes(
    <CreateSandboxDrawer
      open
      caps={caps}
      onClose={vi.fn()}
      onCreated={vi.fn()}
      onCheckAgain={onCheckAgain}
    />,
    { api: fakeApi({ settings }) },
  );
  return within(screen.getByRole("dialog", { name: "New sandbox" }));
}

describe("R11 drawer findings", () => {
  it("names the offered template's missing image rather than the unoffered template's size", async () => {
    const caps = onlyPythonOffered();
    const view = settingsView({
      caps,
      canEdit: false,
      settings: { sizes: ["small"], templates: ["python-data"], images: [] },
    });
    const drawer = renderDrawer(caps, { settings: vi.fn(async () => view) });

    await drawer.findByRole("button", { name: SETTINGS_COPY });
    expect(drawer.getByText("For: your deployment admin")).toBeVisible();
    const preview = drawer.getByTestId("blocked-create-request");
    expect(preview).toHaveTextContent("our Acme Labs workspace");
    expect(preview).toHaveTextContent("Python data");
    expect(preview).toHaveTextContent(MISSING_IMAGE);
    expect(preview).not.toHaveTextContent(/Browser|compatible size/);
    expect(
      drawer.getByText(
        `This workspace offers Python data, but it can't run here. ${MISSING_IMAGE}`,
      ),
    ).toBeVisible();
  });

  it("reports the Sandbox settings timeout when only the list recheck succeeds after a valid open", async () => {
    vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
    const view = settingsView({
      caps: sizeRefusal,
      settings: { sizes: ["xl"] },
    });
    const timeout = new OmegaError({ state: "unavailable", status: 504 });
    const api = fakeApi({
      list: vi
        .fn()
        .mockResolvedValueOnce({ sandboxes: [], caps: CAPS_V2 })
        .mockResolvedValue({ sandboxes: [], caps: sizeRefusal }),
      settings: vi.fn().mockResolvedValue(view),
    });
    const { queryClient } = renderSandboxes(<SandboxesListPage />, { api });
    fireEvent.click(await screen.findByRole("button", { name: "New sandbox" }));
    expect(await screen.findByTestId("create-name")).toBeVisible();
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: sandboxKeys.list("ws-a") });
    });
    const drawer = within(
      await screen.findByRole("dialog", { name: "New sandbox" }),
    );
    const banner = within(
      await screen.findByTestId("sandboxes-create-refusal"),
    );
    await banner.findByText(
      "Too big for the machines this deployment runs sandboxes on.",
    );
    const retry = await drawer.findByRole("button", { name: "Check again" });
    const listReads = api.list.mock.calls.length;
    const settingsReads = api.settings.mock.calls.length;
    api.settings.mockRejectedValue(timeout);
    fireEvent.click(retry);

    const result = within(
      await drawer.findByRole("status", {}, { timeout: 5000 }),
    );
    expect(api.list).toHaveBeenCalledTimes(listReads + 1);
    expect(api.settings).toHaveBeenCalledTimes(settingsReads + 3);
    expect(result.getByText("Couldn't confirm availability")).toBeVisible();
    expect(
      result.getByText(`Tried to read Sandbox settings at ${checkedAt}.`),
    ).toBeVisible();
    expect(
      result.getByText("Sandbox settings took too long to answer (HTTP 504)."),
    ).toBeVisible();
    expect(result.getByText("Try again in a moment.")).toBeVisible();
    expect(
      result.queryByText("Creation is still blocked"),
    ).not.toBeInTheDocument();
    expect(retry).toBeEnabled();
    expect(
      drawer.getByRole("button", { name: "Launch Sandbox" }),
    ).toBeDisabled();
  }, 8000);

  it.each([
    [
      "rate limits the request",
      () => vi.fn().mockRejectedValue({ statusCode: 429 }),
      "The Omega session exchange received too many requests (HTTP 429), so the sandbox check couldn’t start.",
      "Wait a few seconds, then try again.",
    ],
    [
      "refuses access",
      () => vi.fn().mockRejectedValue({ statusCode: 403 }),
      "The Omega session exchange refused access (HTTP 403), so the sandbox check couldn’t start.",
      "Ask your workspace admin to check your Omega access.",
    ],
    [
      "refuses a viewer",
      () =>
        vi.fn().mockRejectedValue({
          statusCode: 403,
          code: "omega_viewer_not_admitted",
        }),
      "The Omega session exchange refused viewer access (HTTP 403), so the sandbox check couldn’t start.",
      "Ask your workspace admin for member access.",
    ],
    [
      "returns no usable session assertion",
      () => vi.fn().mockResolvedValue({ status: 200, data: {} }),
      "The Omega session exchange didn’t return a usable session, so the sandbox check couldn’t start.",
      "Try again in a moment.",
    ],
  ])(
    "explains why the sandbox check did not start when session exchange %s",
    async (_, makePost, cause, next) => {
      vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
      const post = makePost();
      const fetchImpl = vi.fn();
      const api = createSandboxesApi(
        createOmegaClient({
          mintAssertion: createAssertionMinter({ post }),
          fetchImpl,
        }),
      );
      const drawer = renderDrawer(sizeRefusal, {
        settings: vi.fn(async () => settingsView({ caps: sizeRefusal })),
        onCheckAgain: api.list,
      });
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
      expect(result.getByText("Couldn't confirm availability")).toBeVisible();
      expect(
        result.getByText(`Tried to start an Omega session at ${checkedAt}.`),
      ).toBeVisible();
      expect(result.getByText(cause)).toBeVisible();
      expect(result.getByText(next)).toBeVisible();
      expect(
        result.queryByText(/cause is unknown|deployment admin/i),
      ).not.toBeInTheDocument();
    },
  );
});
