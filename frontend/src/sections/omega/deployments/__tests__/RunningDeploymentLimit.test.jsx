import React from "react";
import PropTypes from "prop-types";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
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

/**
 * The settings of a running deployment that has 1 to `max` replicas. The server
 * says `limits` and takes a maximum up to `accepts`.
 */
function openCard({ max, limits, accepts = Infinity }) {
  const saved = [];
  const detail = detailView({
    scale: { min: 1, max, generation: 1 },
    ...(limits ? { limits } : {}),
  });
  const { api } = realApi((route, init = {}) => {
    if (route === `/workspace/deployments/${ID}/scaling`) {
      const { min, max: next } = JSON.parse(init.body);
      if (next > accepts)
        return [400, { error: { code: "validation", message: tooMany(next) } }];
      saved.push({ min, max: next });
      // As the server does: the answer to a change does not repeat the limits.
      const { limits: _limits, ...answer } = detail;
      return [200, { ...answer, scale: { min, max: next, generation: 2 } }];
    }
    if (route === `/workspace/deployments/${ID}`) return [200, detail];
    return [404, { error: { code: "not_found", message: "Not found." } }];
  });
  renderDeployments(<Settings first={detail} />, { api });
  return saved;
}

/** The page reads the deployment again every few seconds: a new object. */
let readAgain;
function Settings({ first }) {
  const [deployment, setDeployment] = React.useState(first);
  readAgain = (changes) =>
    act(() => setDeployment((last) => ({ ...last, ...changes })));
  return <DeploymentEnvSecretsPane deployment={deployment} />;
}
Settings.propTypes = { first: PropTypes.object };

const tooMany = (max) => `Scaling max (${max}) exceeds the replica limit.`;
const serverLimit = (n) => ({
  maxReplicas: n,
  hostMaxReplicas: n,
  limitedBy: "server",
});

describe("The replica limits of a running deployment", () => {
  it("allows no more than the server does, and says so before saving", async () => {
    const saved = openCard({ max: 1, limits: serverLimit(3) });
    expect(screen.getByText("This server allows up to 3")).toBeInTheDocument();
    type(maxBox(), "4");
    expect(maxBox()).toHaveAccessibleDescription(
      "This server allows at most 3 replicas.",
    );
    expect(save()).toBeDisabled();

    type(maxBox(), "3");
    await userEvent.click(save());
    await waitFor(() => expect(saved).toEqual([{ min: 1, max: 3 }]));
    // Known after the change as well, before the deployment is read again.
    await screen.findByText("Scaling settings saved.");
    expect(screen.getByText("This server allows up to 3")).toBeInTheDocument();
  });

  it("names the limit at the minimum when that is above it", () => {
    openCard({ max: 1, limits: serverLimit(3) });
    type(minBox(), "5");
    expect(minBox()).toHaveAccessibleDescription(
      "This server allows at most 3 replicas.",
    );
    expect(save()).toBeDisabled();
  });

  it("says what runs when the saved maximum is above the server's limit, and takes only a change that fits", async () => {
    const saved = openCard({ max: 8, limits: serverLimit(3) });
    expect(maxBox()).toHaveValue(8);
    expect(maxBox()).toHaveAttribute("aria-invalid", "false");
    expect(maxBox()).toHaveAccessibleDescription(
      "This server allows up to 3 and starts no more than that. The saved maximum is still 8.",
    );
    expect(save()).toBeDisabled();

    for (const refused of ["9", "6"]) {
      type(maxBox(), refused);
      expect(maxBox()).toHaveAccessibleDescription(
        "This server allows at most 3 replicas.",
      );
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

  it("takes the server's word also when the page reads a smaller plan", async () => {
    plan.current = "developer";
    const cap = planMaxReplicasFor("developer");
    const saved = openCard({ max: 1, limits: serverLimit(cap + 1) });
    type(maxBox(), String(cap + 1));
    await userEvent.click(save());
    await waitFor(() => expect(saved).toEqual([{ min: 1, max: cap + 1 }]));
  });

  const byPlan = { maxReplicas: 8, hostMaxReplicas: 16, limitedBy: "plan" };
  it.each([
    ["there is no plan to read", null, byPlan],
    ["the page reads a larger plan than the server", "business", byPlan],
    ["the page reads the same plan", "developer", byPlan],
    [
      "an older server does not say whose limit it is",
      null,
      { maxReplicas: 2 },
    ],
    ["an older server's number is the plan's", "developer", { maxReplicas: 2 }],
    [
      "an older server counts with another plan than the page",
      "business",
      { maxReplicas: 2 },
    ],
    ["the server names no limit", "developer", undefined],
  ])("lets a saved maximum be lowered when %s", async (_case, read, limits) => {
    plan.current = read;
    const saved = openCard({ max: 8, limits });
    type(maxBox(), "6");
    expect(save()).toBeEnabled();
    await userEvent.click(save());
    await waitFor(() => expect(saved).toEqual([{ min: 1, max: 6 }]));
  });

  it("shows the server's refusal of a number at that number, until another one is typed", async () => {
    const saved = openCard({
      max: 8,
      limits: { maxReplicas: 3, hostMaxReplicas: 3, limitedBy: "plan" },
      accepts: 3,
    });
    type(maxBox(), "6");
    await userEvent.click(save());
    await waitFor(() =>
      expect(maxBox()).toHaveAccessibleDescription(tooMany(6)),
    );
    expect(maxBox()).toHaveAttribute("aria-invalid", "true");
    expect(screen.queryByTestId("scaling-save-error")).toBeNull();
    expect(saved).toEqual([]);

    // Both stay when the page reads the same deployment again.
    readAgain({});
    expect(maxBox()).toHaveValue(6);
    expect(maxBox()).toHaveAccessibleDescription(tooMany(6));

    type(maxBox(), "3");
    expect(maxBox()).toHaveAttribute("aria-invalid", "false");
    await userEvent.click(save());
    await waitFor(() => expect(saved).toEqual([{ min: 1, max: 3 }]));
  });

  it("takes a refusal away with its number when the saved limits change meanwhile", async () => {
    openCard({ max: 4, limits: { maxReplicas: 2 }, accepts: 2 });
    type(maxBox(), "6");
    await userEvent.click(save());
    await waitFor(() =>
      expect(maxBox()).toHaveAccessibleDescription(tooMany(6)),
    );
    readAgain({ scale: { min: 1, max: 2, generation: 2 } });
    expect(maxBox()).toHaveValue(2);
    expect(maxBox()).toHaveAttribute("aria-invalid", "false");
  });

  it("offers no replica limits where scaling is not set up", () => {
    openCard({ max: 1, limits: serverLimit(null) });
    expect(screen.getByTestId("scaling-off")).toBeInTheDocument();
    expect(screen.queryByTestId("scaling-save-btn")).toBeNull();
  });

  it("sets no limit of its own for a server that names none", async () => {
    const saved = openCard({ max: 1 });
    expect(maxBox()).toHaveAccessibleDescription(
      "The server checks this number when you send it.",
    );
    type(maxBox(), "8");
    await userEvent.click(save());
    await waitFor(() => expect(saved).toEqual([{ min: 1, max: 8 }]));
  });
});
