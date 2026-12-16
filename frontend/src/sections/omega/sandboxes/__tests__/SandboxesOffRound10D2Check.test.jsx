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
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const RESULT = "sandbox-refusal-check-result";
const IMAGE_LIMIT = "Its image is larger than this deployment allows.";

function refused(field, reason = IMAGE_LIMIT) {
  const key = field === "size" ? "sizes" : "templates";
  const id = field === "size" ? "xl" : "python-data";
  const caps = {
    ...CAPS_V2,
    settings: { canEdit: true },
    [key]: CAPS_V2[key]
      .filter((item) => item.id === id)
      .map((item) => ({
        ...item,
        available: false,
        refusedBy: "host",
        reason,
      })),
    createRefusal: {
      field,
      code: "sandboxes_unavailable",
      reason: `No ${field} can run.`,
    },
  };
  return settingsView({ caps, settings: { [key]: [id] } });
}

function reads(getView) {
  return fakeApi({
    list: vi.fn(async () => ({ sandboxes: [], caps: getView().caps })),
    settings: vi.fn(async () => getView()),
  });
}

function check(banner) {
  fireEvent.click(within(banner).getByRole("button", { name: "Check again" }));
  return within(banner).findByTestId(RESULT);
}

function readInBackground(queryClient) {
  return act(() =>
    queryClient.refetchQueries({ queryKey: sandboxKeys.all("ws-a") }),
  );
}

describe("R10 timed refusal warnings", () => {
  it("does not relabel an earlier check when a background read finds a different refusal", async () => {
    let view = refused("size");
    const { queryClient } = renderSandboxes(<SandboxesListPage />, {
      api: reads(() => view),
    });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    const sized = () => expect(banner).toHaveTextContent(/make XL available/);
    await waitFor(sized);
    const checked = (await check(banner)).textContent;
    expect(checked).toContain("Checked this deployment's sizes");

    await readInBackground(queryClient);
    expect(within(banner).getByTestId(RESULT)).toHaveTextContent(
      checked.trim(),
    );

    view = refused("template");
    await readInBackground(queryClient);
    await within(banner).findByText(/make Python data available/);
    expect(within(banner).queryByTestId(RESULT)).not.toBeInTheDocument();

    view = refused("size");
    await readInBackground(queryClient);
    await waitFor(sized);
    expect(within(banner).queryByTestId(RESULT)).not.toBeInTheDocument();
  });

  it("preserves the template image limit in the result even when the banner leaves reasons on the Settings rows", async () => {
    const view = refused("template");
    renderSandboxes(<SandboxSettingsPage />, { api: reads(() => view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(
      within(banner).getByRole("heading").nextElementSibling,
    ).not.toHaveTextContent(IMAGE_LIMIT);
    expect(
      within(banner).getByRole("group", { name: "Request preview" }),
    ).toHaveTextContent(IMAGE_LIMIT);
    expect(await check(banner)).toHaveTextContent(
      `Python data: ${IMAGE_LIMIT}`,
    );
  });

  it("clears a check when only the known reason changes and reports the new reason after another check", async () => {
    let view = refused("template");
    const { queryClient } = renderSandboxes(<SandboxesListPage />, {
      api: reads(() => view),
    });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await within(banner).findByText(IMAGE_LIMIT);
    await check(banner);

    const reason = "This template's image format isn't supported here.";
    view = refused("template", reason);
    await readInBackground(queryClient);
    await within(banner).findByText(reason);
    expect(within(banner).queryByTestId(RESULT)).not.toBeInTheDocument();
    expect(await check(banner)).toHaveTextContent(`Python data: ${reason}`);
  });
});
