import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { applyExecEnd, startExec } from "../lib/execOutput";
import { resumeErrorText, sandboxErrorText } from "../lib/offerCopy";
import { CAPS_V2, fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { session, workspace } from "./session-mock";

const viewer = vi.hoisted(() => ({ isCloud: true, role: "Owner" }));
vi.mock("src/hooks/useDeploymentMode", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentMode: () => ({ isCloud: viewer.isCloud }),
}));
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({
    authenticated: false,
    user: { organization_role: viewer.role },
    role: viewer.role,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: CreateSandboxDrawer } = await import(
  "../create/CreateSandboxDrawer"
);
const { default: DetailActions } = await import("../detail/DetailActions");

const refusal = (message = "insufficient_credits") =>
  new OmegaError({
    state: "error",
    status: 402,
    code: "quota_exceeded",
    reason: "insufficient_credits",
    message,
  });
const WORDS =
  "Your organization has no credit left, so nothing was started. An owner can add credit or choose a plan.";
const ON_HOLD =
  "This organization's account is on hold because a payment is open, so no sandbox can start.";
const PLANS = "/dashboard/settings/pricing";
const refuse = vi.fn(async () => {
  throw refusal();
});

beforeEach(() => {
  Object.assign(viewer, { isCloud: true, role: "Owner" });
  Object.assign(session, { state: "ready", code: null, message: null });
});

describe("Out of credit", () => {
  it("is said in words, with the server's own sentence when it sends one", () => {
    for (const text of [sandboxErrorText, resumeErrorText]) {
      expect(text(refusal())).toBe(WORDS);
      expect(text(refusal(ON_HOLD))).toBe(ON_HOLD);
    }
    // The running limit is another refusal with the same code.
    expect(
      resumeErrorText(
        new OmegaError({ state: "error", status: 409, code: "quota_exceeded" }),
      ),
    ).toMatch(/running-sandbox limit/);
  });

  it("is why a command did not run, awake or asleep, and not the running limit", () => {
    const result = { ok: false, ...refusal(), message: "insufficient_credits" };
    result.status = 402;
    for (const waking of [false, true]) {
      expect(applyExecEnd(startExec("ls", { waking }), result).error).toBe(
        `The command didn't run. ${WORDS}`,
      );
    }
  });

  it("leads from the form for a new sandbox to the plans", async () => {
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: fakeApi({ create: refuse }) },
    );
    fireEvent.click(await screen.findByTestId("create-submit"));
    expect(await screen.findByTestId("create-error")).toHaveTextContent(WORDS);
    expect(screen.getByTestId("create-error-plans")).toHaveAttribute(
      "href",
      PLANS,
    );
  });

  it.each([
    ["Fork", "sandbox-fork", sandboxView(), "fork"],
    [
      "Resume",
      "sandbox-resume",
      sandboxView({ state: "hibernated", hibernatesAt: undefined }),
      "resume",
    ],
  ])("leads from %s to the plans", async (_name, button, sandbox, verb) => {
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ [verb]: refuse }),
    });
    fireEvent.click(await screen.findByTestId(button));
    expect(await screen.findByText(WORDS)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "See plans" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(PLANS),
    );
  });

  it("offers no way to the plans to a member, who can't open them", async () => {
    viewer.role = "Member";
    renderSandboxes(<DetailActions sandbox={sandboxView()} />, {
      api: fakeApi({ fork: refuse }),
    });
    fireEvent.click(await screen.findByTestId("sandbox-fork"));
    expect(await screen.findByText(WORDS)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "See plans" })).toBeNull();
  });
});
