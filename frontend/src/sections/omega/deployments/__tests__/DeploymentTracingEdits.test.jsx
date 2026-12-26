import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import {
  deployInput,
  formSettings,
  noEdits,
  recordEdits,
  redeployBase,
} from "../lib/redeploy";
import { replicaCapOf } from "../lib/scalingTracing";
import { settingsProblems } from "../lib/settingsForm";
import {
  ID,
  detailView,
  realApi,
  renderDeployments,
  revisionView,
  summaryOf,
} from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => auth,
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
  useDeploymentPlan: () => "enterprise",
}));

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});
afterEach(() => {
  vi.restoreAllMocks();
});

const NEW = "/dashboard/deployments/new";
const OTHER = "dep-fedcba9876543210";
const ON = { enabled: true, captureContent: true };
const OFF = { enabled: false, captureContent: false };
const NO_CONTENT = { enabled: true, captureContent: false };

/** A deployment with this stored tracing, not linked to an Observe project. */
const named = (name, observe, overrides = {}) =>
  detailView({
    name,
    redeploy: { keepEnv: true },
    scale: { min: 1, max: 1, generation: 1 },
    observe: { projectName: `deploy/${name}`, relay: "on", ...observe },
    revisions: [revisionView(2, { status: "live", env: {} })],
    ...overrides,
  });

/** The real client over an engine that has these deployments. */
function engineWith(...details) {
  const creates = [];
  const state = { details, broken: false };
  const { api } = realApi((route, init = {}) => {
    if (route === "/workspace/deployments" && init.method === "POST") {
      creates.push(JSON.parse(init.body));
      return [202, detailView({ status: "queued", revision: 3 })];
    }
    if (route === "/workspace/deployments")
      return [200, { deployments: state.details.map(summaryOf) }];
    if (route === "/workspace/credentials") return [200, { credentials: [] }];
    const one = state.details.find(
      ({ id }) => route === `/workspace/deployments/${id}`,
    );
    return one && !state.broken
      ? [200, one]
      : [500, { error: { code: "internal", message: "Broken." } }];
  });
  api.logs = vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) }));
  return { api, creates, state };
}

const tick = () =>
  userEvent.click(screen.getByTestId("preflight-tracing-checkbox"));
const next = () => userEvent.click(screen.getByTestId("wizard-continue"));
const traced = () => screen.findByTestId("tracing-enable-switch");
const content = () => screen.getByTestId("tracing-content-checkbox");
const flip = async () => userEvent.click(await traced());
const review = () => screen.getByTestId("deploy-review");
const nameField = () => screen.getByTestId("deployment-name");
const typeName = async (name) => {
  await userEvent.clear(nameField());
  await userEvent.type(nameField(), name);
};

/** Opens the page and goes to Settings; `first` runs on the Source step. */
async function openSettings(engine, { route = NEW, first } = {}) {
  const view = renderDeployments(<DeploymentNewPage />, {
    api: engine.api,
    route,
  });
  await screen.findByTestId("sample-use");
  await first?.();
  await userEvent.click(screen.getByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await next();
  await screen.findByTestId("wizard-step-settings");
  return view;
}

async function deploy(engine) {
  await userEvent.click(screen.getByTestId("deploy-submit"));
  await waitFor(() => expect(engine.creates).toHaveLength(1));
  return engine.creates[0];
}

const link = { route: `${NEW}?deployment=${ID}` };

describe("Tracing nobody touched", () => {
  it("does not follow the filled-in name of a traced deployment to a new one", async () => {
    const probe = engineWith();
    const { unmount } = await openSettings(probe);
    const filledIn = nameField().value;
    unmount();

    const engine = engineWith(named(filledIn, ON));
    await openSettings(engine);
    expect(nameField()).toHaveValue(filledIn);
    expect(await traced()).toBeChecked();
    await typeName("brand-new");
    expect(await traced()).not.toBeChecked();
    expect(screen.queryByTestId("tracing-left-out")).toBeNull();
    await next();
    const body = await deploy(engine);
    expect(body).toMatchObject({ name: "brand-new", observe: OFF, env: {} });
  });

  it("does not follow a pause in typing from one deployment to another", async () => {
    const engine = engineWith(
      named("greeter", ON),
      named("greeter-prod", OFF, { id: OTHER }),
    );
    await openSettings(engine);
    await typeName("greeter");
    expect(await traced()).toBeChecked();
    await userEvent.type(nameField(), "-prod");
    await waitFor(() =>
      expect(screen.getByTestId("redeploy-notice")).toHaveTextContent(
        "greeter-prod",
      ),
    );
    expect(await traced()).not.toBeChecked();
    await next();
    expect(review()).toHaveTextContent("Observe tracingOff · stays as it is");
    expect(await deploy(engine)).not.toHaveProperty("observe");
  });
});

describe("Texts that the server keeps out of the traces", () => {
  it("are not promised for a new version, and what was saved is not changed", async () => {
    const contentRule = { content: false, masked: true };
    const engine = engineWith(named("greeter", { ...ON, contentRule }));
    await openSettings(engine, link);
    expect(await traced()).toBeChecked();
    expect(content()).not.toBeChecked();
    expect(content()).toBeDisabled();
    expect(screen.getByTestId("tracing-rule")).toHaveTextContent(
      "What was asked and answered is kept out of this workspace's traces",
    );
    await next();
    expect(review()).toHaveTextContent(
      "On → deploy/greeter · without inputs and outputs, which this server keeps out · stays as it is",
    );
    expect(await deploy(engine)).not.toHaveProperty("observe");
  });
});

describe("Tracing the person changed", () => {
  it("does not switch content capture on in a deployment that has it off", async () => {
    const engine = engineWith(named("private-bot", NO_CONTENT));
    await openSettings(engine, { first: tick });
    await typeName("private-bot");
    expect(await traced()).toBeChecked();
    expect(content()).not.toBeChecked();
    await next();
    expect(review()).toHaveTextContent(
      "On → deploy/private-bot · without inputs and outputs · stays as it is",
    );
    // Left out, the server keeps { enabled: true, captureContent: false }.
    expect(await deploy(engine)).not.toHaveProperty("observe");
  });

  it.each([
    [
      "on where it was off, without content as stored",
      OFF,
      NO_CONTENT,
      "On → deploy/greeter · without inputs and outputs · changed, was off",
    ],
    [
      "off where calls were recorded with their content",
      ON,
      OFF,
      "changed, was on with inputs and outputs",
    ],
    [
      "on where the server does not say how it was",
      {},
      ON,
      "On → deploy/greeter · with inputs and outputs · changed",
    ],
  ])("switches it %s", async (_case, stored, sent, words) => {
    const engine = engineWith(named("greeter", stored));
    await openSettings(engine, link);
    await flip();
    await next();
    expect(review()).toHaveTextContent(words);
    expect((await deploy(engine)).observe).toEqual(sent);
  });

  it("records a new deployment's calls with their content, and says so", async () => {
    const engine = engineWith();
    await openSettings(engine, { first: tick });
    await typeName("brand-new");
    await next();
    expect(review()).toHaveTextContent(
      "On → deploy/brand-new · with inputs and outputs",
    );
    expect((await deploy(engine)).observe).toEqual(ON);
  });

  it("records content where it was off only when the person ticks that", async () => {
    const engine = engineWith(named("greeter", NO_CONTENT));
    await openSettings(engine, link);
    await traced();
    await userEvent.click(content());
    await next();
    expect(review()).toHaveTextContent(
      "with inputs and outputs · changed, was on without inputs and outputs",
    );
    expect((await deploy(engine)).observe).toEqual(ON);
  });

  it("stays with the deployment it was changed for, and says so", async () => {
    const engine = engineWith(named("greeter", OFF));
    await openSettings(engine);
    await typeName("greeter");
    await screen.findByTestId("redeploy-notice");
    await flip();
    expect(await traced()).toBeChecked();

    await userEvent.type(nameField(), "-two");
    expect(await traced()).not.toBeChecked();
    expect(screen.getByTestId("tracing-left-out")).toHaveTextContent(
      "does not apply to greeter-two",
    );

    await typeName("greeter");
    await screen.findByTestId("redeploy-notice");
    expect(await traced()).toBeChecked();
    expect(screen.queryByTestId("tracing-left-out")).toBeNull();
  });
});

describe("An edit of tracing", () => {
  const cap = replicaCapOf({ limit: undefined, plan: "enterprise" });
  const change = (edits, base, tracing) => {
    const settings = formSettings(edits, base, cap);
    return recordEdits(edits, settings, {
      ...settings,
      tracing: { ...settings.tracing, ...tracing },
    });
  };

  it("holds only the fields the person changed, and for which deployment", () => {
    const base = redeployBase(named("greeter", NO_CONTENT));
    const edits = change(noEdits("greeter"), base, { enabled: true });
    expect(edits.tracing).toEqual({ of: ID, fields: {} });
    expect(change(edits, base, { enabled: false }).tracing).toEqual({
      of: ID,
      fields: { enabled: false },
    });
    const settings = formSettings(edits, base, cap);
    expect(settings.tracing).toMatchObject(NO_CONTENT);
    const checks = settingsProblems(settings);
    expect(deployInput({ bundle: {}, settings, checks })).not.toHaveProperty(
      "observe",
    );
  });
});

describe("What a new version starts from", () => {
  it("is the live version, not a newer one that failed", async () => {
    const engine = engineWith(
      named("greeter", OFF, {
        revisions: [
          revisionView(3, { status: "failed", env: { BROKEN: "x" } }),
          revisionView(2, { status: "live", env: { GOOD: "x" } }),
        ],
      }),
    );
    await openSettings(engine, link);
    await next();
    expect((await deploy(engine)).keepEnv).toEqual(["GOOD"]);
  });

  it("holds Deploy when a deployment took the new name during the review", async () => {
    const engine = engineWith();
    const { queryClient } = await openSettings(engine);
    await typeName("greeter");
    await next();
    expect(screen.getByTestId("deploy-submit")).toBeEnabled();
    engine.state.details = [named("greeter", OFF)];
    engine.state.broken = true;
    await queryClient.invalidateQueries();
    expect(await screen.findByTestId("review-outdated")).toBeInTheDocument();
    expect(screen.getByTestId("deploy-submit")).toBeDisabled();
  });
});
