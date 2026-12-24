import { fireEvent, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import {
  ID,
  detailView,
  realApi,
  renderDeployments,
  summaryOf,
} from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("../lib/useDeploymentPlan", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentPlan: () => null,
}));

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

const NEW = "/dashboard/deployments/new";
const OWN =
  "Each replica has its own disk. For notes or files that all replicas must see, use a shared store or set the maximum to 1.";
const SERVER = {
  shared: false,
  note: "Each replica has its own disk: files that one replica saves are not there for the others.",
};
const AGENT = {
  shared: false,
  note: "Each replica has its own disk. This agent has saved 3 files on its own disk.",
  savedFiles: 3,
};

const type = (id, value) =>
  fireEvent.change(screen.getByTestId(id), { target: { value } });
const inCard = () => screen.queryByTestId("scaling-own-disk-note");
const inReview = () => screen.queryByTestId("review-own-disk-note");

/** The server says `server` beside its limits, and `detail` for a deployment. */
function engineWith({ server, detail }) {
  const saved = [];
  const { api } = realApi((route, init = {}) => {
    if (route === `/workspace/deployments/${ID}/scaling`) {
      const { min, max } = JSON.parse(init.body);
      saved.push({ min, max });
      const scale = { min, max, generation: 2 };
      return [200, { ...detail, scale, replicaFiles: AGENT }];
    }
    if (route === "/workspace/deployments/limits") return [200, { server }];
    if (route === "/workspace/deployments")
      return [200, { deployments: detail ? [summaryOf(detail)] : [] }];
    if (route === `/workspace/deployments/${ID}` && detail)
      return [200, detail];
    if (route === "/workspace/credentials") return [200, { credentials: [] }];
    return [404, { error: { code: "not_found", message: "Not found." } }];
  });
  return { api, saved };
}

async function openSettings(engine, route = NEW) {
  renderDeployments(<DeploymentNewPage />, { api: engine.api, route });
  await userEvent.click(await screen.findByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await userEvent.click(screen.getByTestId("wizard-continue"));
  await screen.findByTestId("scaling-controls-section");
}
const openReview = async () => {
  await userEvent.click(screen.getByTestId("wizard-continue"));
  await screen.findByTestId("deploy-review");
};

describe("Files of a deployment that may have more than one replica", () => {
  it("says what the server says, in the form and in the review", async () => {
    await openSettings(
      engineWith({ server: { maxReplicas: 5, replicaFiles: SERVER } }),
    );
    type("scaling-max-replicas", "2");
    expect(inCard()).toHaveTextContent(SERVER.note);
    await openReview();
    expect(inReview()).toHaveTextContent(SERVER.note);
  });

  it("says it in its own words for a server that does not", async () => {
    await openSettings(engineWith({ server: { maxReplicas: 5 } }));
    type("scaling-max-replicas", "2");
    expect(inCard()).toHaveTextContent(OWN);
    await openReview();
    expect(inReview()).toHaveTextContent(OWN);
  });

  it("says nothing for one replica", async () => {
    await openSettings(
      engineWith({ server: { maxReplicas: 5, replicaFiles: SERVER } }),
    );
    type("scaling-max-replicas", "1");
    expect(inCard()).toBeNull();
    await openReview();
    expect(inReview()).toBeNull();
  });

  it("says what is known of this agent when it gets a new version", async () => {
    const detail = detailView({
      redeploy: { keepEnv: true },
      scale: { min: 1, max: 2, generation: 1 },
      replicaFiles: AGENT,
    });
    await openSettings(
      engineWith({ server: { maxReplicas: 5, replicaFiles: SERVER }, detail }),
      `${NEW}?deployment=${ID}`,
    );
    expect(inCard()).toHaveTextContent(AGENT.note);
    await openReview();
    expect(inReview()).toHaveTextContent(AGENT.note);
  });

  it("says it on the card of a running one, and takes over what the answer to a change says", async () => {
    const detail = detailView({
      scale: { min: 1, max: 1, generation: 1 },
      replicaFiles: SERVER,
    });
    const engine = engineWith({ detail });
    renderDeployments(<DeploymentEnvSecretsPane deployment={detail} />, {
      api: engine.api,
    });
    expect(inCard()).toBeNull();
    type("scaling-max-replicas", "2");
    expect(inCard()).toHaveTextContent(SERVER.note);
    await userEvent.click(screen.getByTestId("scaling-save-btn"));
    expect(await screen.findByText(AGENT.note)).toBe(inCard());
    expect(engine.saved).toEqual([{ min: 1, max: 2 }]);
  });
});
