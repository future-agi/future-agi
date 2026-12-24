import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { planMaxReplicasFor } from "../lib/scalingTracing";
import { ID, detailView, realApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

const plan = vi.hoisted(() => ({ current: null }));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("../lib/useDeploymentPlan", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentPlan: () => plan.current,
}));

beforeEach(() => {
  plan.current = null;
  Object.assign(session, { state: "ready", code: null, message: null });
});

const maxBox = () => screen.getByTestId("scaling-max-replicas");
const minBox = () => screen.getByTestId("scaling-min-replicas");
const save = () => screen.getByTestId("scaling-save-btn");
const type = (box, value) => fireEvent.change(box, { target: { value } });

/** The settings of a running deployment that has 1 to `max` replicas. */
function openCard({ max, limits }) {
  const saved = [];
  const detail = detailView({
    scale: { min: 1, max, generation: 1 },
    ...(limits ? { limits } : {}),
  });
  const { api } = realApi((route, init = {}) => {
    if (route === `/workspace/deployments/${ID}/scaling`) {
      const { min, max: next } = JSON.parse(init.body);
      saved.push({ min, max: next });
      return [200, { ...detail, scale: { min, max: next, generation: 2 } }];
    }
    if (route === `/workspace/deployments/${ID}`) return [200, detail];
    return [404, { error: { code: "not_found", message: "Not found." } }];
  });
  renderDeployments(<DeploymentEnvSecretsPane deployment={detail} />, { api });
  return saved;
}

describe("The replica limits of a running deployment", () => {
  it("allows no more than the server does, and says so before saving", async () => {
    const saved = openCard({ max: 1, limits: { maxReplicas: 3 } });
    expect(screen.getByText("This server allows up to 3")).toBeInTheDocument();
    type(maxBox(), "4");
    expect(
      screen.getByText("This server allows at most 3 replicas."),
    ).toBeInTheDocument();
    expect(save()).toBeDisabled();

    type(maxBox(), "3");
    await userEvent.click(save());
    await waitFor(() => expect(saved).toEqual([{ min: 1, max: 3 }]));
  });

  it("shows an older maximum above the server's limit without an error, and takes only a change that fits", async () => {
    const saved = openCard({ max: 8, limits: { maxReplicas: 3 } });
    expect(maxBox()).toHaveValue(8);
    expect(maxBox()).toHaveAttribute("aria-invalid", "false");
    expect(
      screen.getByText(
        "This server allows up to 3. It has 8 now, which stays until you change the limits.",
      ),
    ).toBeInTheDocument();
    expect(save()).toBeDisabled();

    for (const refused of ["9", "6"]) {
      type(maxBox(), refused);
      expect(
        screen.getByText("This server allows at most 3 replicas."),
      ).toBeInTheDocument();
      expect(save()).toBeDisabled();
    }
    // Another minimum sends both numbers, and the server checks the maximum.
    type(maxBox(), "8");
    type(minBox(), "2");
    expect(save()).toBeDisabled();

    type(maxBox(), "3");
    await userEvent.click(save());
    await waitFor(() => expect(saved).toEqual([{ min: 2, max: 3 }]));
  });

  it("lets an older maximum above the plan's limit be kept or lowered, never raised", async () => {
    plan.current = "team";
    const cap = planMaxReplicasFor("team");
    const saved = openCard({ max: cap + 3, limits: { maxReplicas: cap } });
    expect(
      screen.getByText(/You can keep or lower this limit/),
    ).toBeInTheDocument();
    type(maxBox(), String(cap + 4));
    expect(save()).toBeDisabled();

    type(maxBox(), String(cap + 2));
    await userEvent.click(save());
    await waitFor(() => expect(saved).toEqual([{ min: 1, max: cap + 2 }]));
  });

  it("offers no replica limits where scaling is not set up", () => {
    openCard({ max: 1, limits: { maxReplicas: null } });
    expect(screen.getByTestId("scaling-off")).toBeInTheDocument();
    expect(screen.queryByTestId("scaling-save-btn")).toBeNull();
  });

  it("sets no limit of its own for a server that names none", async () => {
    const saved = openCard({ max: 1 });
    expect(
      screen.getByText("The server checks this number when you send it."),
    ).toBeInTheDocument();
    type(maxBox(), "8");
    await userEvent.click(save());
    await waitFor(() => expect(saved).toEqual([{ min: 1, max: 8 }]));
  });
});
