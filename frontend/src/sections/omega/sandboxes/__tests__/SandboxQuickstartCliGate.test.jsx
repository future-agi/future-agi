import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { session, workspace } from "./session-mock";

const releasedParts = new Set();

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("src/sections/omega/shell/useOmegaPart", () => ({
  useOmegaPart: (part) => releasedParts.has(part),
  default: (part) => releasedParts.has(part),
}));

import SandboxesListPage from "../SandboxesListPage";
import {
  CAPS_V2,
  PROVIDER,
  fakeApi,
  renderSandboxes,
  sandboxView,
} from "./helpers";

const readyApi = () =>
  fakeApi({
    list: vi.fn(async () => ({
      sandboxes: [sandboxView()],
      caps: CAPS_V2,
      provider: PROVIDER,
    })),
  });

describe("SandboxesListPage quickstart CLI tab release gating", () => {
  beforeEach(() => {
    Object.assign(session, {
      state: "ready",
      code: null,
      title: null,
      message: null,
    });
    releasedParts.clear();
  });

  it("does NOT show the CLI tab when only DEPLOY_CLI is released", async () => {
    releasedParts.add(OMEGA_PART.DEPLOY_CLI);

    renderSandboxes(<SandboxesListPage />, { api: readyApi() });
    fireEvent.click(await screen.findByTestId("sandbox-sdk-quickstart"));

    expect(screen.getByTestId("sandbox-sdk-modal")).toBeInTheDocument();
    expect(screen.getByTestId("sdk-tab-rest")).toBeInTheDocument();
    expect(screen.queryByTestId("sdk-tab-python")).toBeNull();
    expect(screen.queryByTestId("sdk-tab-cli")).toBeNull();
  });

  it("shows Python and CLI tabs with FI_BASE_URL when SDK_PYTHON is released (even with DEPLOY_CLI off)", async () => {
    releasedParts.add(OMEGA_PART.SDK_PYTHON);

    renderSandboxes(<SandboxesListPage />, { api: readyApi() });
    fireEvent.click(await screen.findByTestId("sandbox-sdk-quickstart"));

    const modal = screen.getByTestId("sandbox-sdk-modal");
    const expectedBase = `${window.location.origin}/omega/api`;
    expect(screen.getByTestId("sdk-tab-python")).toBeInTheDocument();
    expect(screen.getByTestId("sdk-tab-rest")).toBeInTheDocument();
    expect(screen.getByTestId("sdk-tab-cli")).toBeInTheDocument();
    expect(modal.textContent).toContain(
      `os.environ["FI_BASE_URL"] = "${expectedBase}"`,
    );
    expect(modal.textContent).toContain('os.environ.setdefault("FI_API_KEY"');
    expect(modal.textContent).toContain(
      'os.environ.setdefault("FI_SECRET_KEY"',
    );

    fireEvent.click(screen.getByTestId("sdk-tab-cli"));
    expect(modal.textContent).toContain(`export FI_BASE_URL='${expectedBase}'`);
    expect(modal.textContent).toContain('export FI_API_KEY="${FI_API_KEY:-');
    expect(modal.textContent).toContain(
      'export FI_SECRET_KEY="${FI_SECRET_KEY:-',
    );
    expect(modal.textContent).toContain("futureagi-py sandbox create");
    expect(modal.textContent).toContain("futureagi-py sandbox exec");
    expect(modal.textContent).not.toContain("futureagi sandbox ");
  });
});
