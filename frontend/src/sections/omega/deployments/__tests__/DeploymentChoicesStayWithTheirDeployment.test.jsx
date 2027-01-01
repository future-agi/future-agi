import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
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
const LINK = `${NEW}?deployment=${ID}`;
const KEYS = ["MAIL_KEY", "OPENAI_API_KEY"];

/** A running deployment with the Studio page on and one secret. */
const named = (name, overrides = {}) =>
  detailView({
    name,
    redeploy: { keepEnv: true },
    scale: { min: 1, max: 2, generation: 1 },
    observe: { projectName: `deploy/${name}`, enabled: false, relay: "on" },
    revisions: [
      revisionView(2, {
        status: "live",
        env: {},
        secretRefs: ["OPENAI_API_KEY"],
        studio: true,
      }),
    ],
    ...overrides,
  });

/** The real client over an engine that has these deployments. */
function engineWith(...details) {
  const creates = [];
  const { api } = realApi((route, init = {}) => {
    if (route === "/workspace/deployments" && init.method === "POST") {
      creates.push(JSON.parse(init.body));
      return [202, detailView({ status: "queued", revision: 3 })];
    }
    if (route === "/workspace/deployments")
      return [200, { deployments: details.map(summaryOf) }];
    if (route === "/workspace/credentials")
      return [
        200,
        {
          credentials: KEYS.map((name) => ({
            id: `cred_${name}`,
            name,
            status: "active",
          })),
        },
      ];
    const one = details.find(
      ({ id }) => route === `/workspace/deployments/${id}`,
    );
    return one
      ? [200, one]
      : [404, { error: { code: "not_found", message: "Not found." } }];
  });
  api.logs = vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) }));
  return { api, creates };
}

async function openSettings(engine, route = NEW) {
  renderDeployments(<DeploymentNewPage />, { api: engine.api, route });
  await userEvent.click(await screen.findByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await next();
  await screen.findByTestId("wizard-step-settings");
}

const next = () => userEvent.click(screen.getByTestId("wizard-continue"));
const review = () => screen.getByTestId("deploy-review");
const studio = () => screen.getByLabelText("Serve the Studio page");
const secret = (name) => screen.findByLabelText(`Secret ${name}`);
const maximum = () => screen.getByTestId("scaling-max-replicas");
const minimum = () => screen.getByTestId("scaling-min-replicas");
const leftOut = () => screen.queryByTestId("changes-left-out");
const raised = () => screen.queryByTestId("studio-min-replicas-note");

/** Types the name of a deployment and waits until its settings are shown. */
async function choose(name) {
  const field = screen.getByTestId("deployment-name");
  await userEvent.clear(field);
  await userEvent.type(field, name);
  await waitFor(() =>
    expect(screen.getByTestId("redeploy-notice")).toHaveTextContent(
      `the settings of ${name}.`,
    ),
  );
}

async function deploy(engine) {
  await userEvent.click(screen.getByTestId("deploy-submit"));
  await waitFor(() => expect(engine.creates).toHaveLength(1));
  return engine.creates[0];
}

describe("What was changed for one deployment", () => {
  const two = () =>
    engineWith(
      named("greeter"),
      named("mailer", { id: "dep-fedcba9876543210" }),
    );
  async function changeGreeter() {
    await choose("greeter");
    await userEvent.click(await secret("OPENAI_API_KEY"));
    await userEvent.click(await secret("MAIL_KEY"));
    fireEvent.change(maximum(), { target: { value: "5" } });
    await userEvent.click(studio());
  }

  it("is not done to another one whose name is typed next, and the page says so", async () => {
    const engine = two();
    await openSettings(engine);
    await changeGreeter();
    expect(leftOut()).toBeNull();

    await choose("mailer");
    expect(studio()).toBeChecked();
    expect(await secret("OPENAI_API_KEY")).toBeChecked();
    expect(await secret("MAIL_KEY")).not.toBeChecked();
    expect(maximum()).toHaveValue(2);
    expect(leftOut()).toHaveTextContent(
      "You changed secrets, the replica limits, and the Studio page before this name was chosen. That does not apply to mailer; change it here if you want it.",
    );

    await next();
    expect(review()).not.toHaveTextContent("changed");
    expect(review()).not.toHaveTextContent("Removed");
    const body = await deploy(engine);
    expect(body).toMatchObject({
      name: "mailer",
      secretRefs: ["OPENAI_API_KEY"],
      serve: { studio: true },
    });
    expect(body).not.toHaveProperty("scale");
  });

  it("is there again when its name is typed again, and is sent", async () => {
    const engine = two();
    await openSettings(engine);
    await changeGreeter();
    await choose("mailer");
    await choose("greeter");
    expect(leftOut()).toBeNull();
    expect(studio()).not.toBeChecked();
    expect(maximum()).toHaveValue(5);
    await next();
    expect(await deploy(engine)).toMatchObject({
      name: "greeter",
      secretRefs: ["MAIL_KEY"],
      serve: { studio: false },
      scale: { min: 1, max: 5 },
    });
  });

  it("makes room for what is changed for the next one", async () => {
    const engine = two();
    await openSettings(engine);
    await changeGreeter();
    await choose("mailer");
    await userEvent.click(await secret("MAIL_KEY"));
    expect(leftOut()).toBeNull();
    await next();
    const body = await deploy(engine);
    expect(body).toMatchObject({
      name: "mailer",
      secretRefs: ["MAIL_KEY", "OPENAI_API_KEY"],
      serve: { studio: true },
    });
    expect(body).not.toHaveProperty("scale");
  });
});

describe("A secret that was ticked before the name was in use", () => {
  it("is added, also when another one is changed afterwards", async () => {
    const engine = engineWith(named("greeter"));
    await openSettings(engine);
    await userEvent.click(await secret("MAIL_KEY"));
    await choose("greeter");
    expect(await secret("MAIL_KEY")).toBeChecked();
    expect(leftOut()).toBeNull();
    await userEvent.click(await secret("OPENAI_API_KEY"));
    expect(await secret("MAIL_KEY")).toBeChecked();
    await next();
    expect((await deploy(engine)).secretRefs).toEqual(["MAIL_KEY"]);
  });

  it("takes nothing from the deployment when it was unticked again", async () => {
    const engine = engineWith(named("greeter"));
    await openSettings(engine);
    await userEvent.click(await secret("OPENAI_API_KEY"));
    await userEvent.click(await secret("OPENAI_API_KEY"));
    await choose("greeter");
    expect(await secret("OPENAI_API_KEY")).toBeChecked();
    await next();
    expect(review()).not.toHaveTextContent("Removed");
    expect((await deploy(engine)).secretRefs).toEqual(["OPENAI_API_KEY"]);
  });
});

// The server refuses this pair today; a deployment from before can have it.
describe("A deployment with the Studio page on and a minimum of 0", () => {
  const old = () =>
    engineWith(named("greeter", { scale: { min: 0, max: 2, generation: 1 } }));

  it("gets a replica that stays on, and the page says why", async () => {
    const engine = old();
    await openSettings(engine, LINK);
    expect(minimum()).toHaveValue(1);
    expect(raised()).toHaveTextContent(
      "Min replicas was raised to 1: the Studio page needs a replica that stays on.",
    );
    await next();
    expect(review()).toHaveTextContent(/1–2 replicas.*changed, was 0–2/);
    expect((await deploy(engine)).scale).toEqual({ min: 1, max: 2 });
  });

  it("keeps its minimum when the Studio page is turned off", async () => {
    const engine = old();
    await openSettings(engine, LINK);
    await userEvent.click(studio());
    expect(minimum()).toHaveValue(0);
    expect(raised()).toBeNull();
    await next();
    expect(review()).toHaveTextContent(/0–2 replicas.*stays as it is/);
    const body = await deploy(engine);
    expect(body).toMatchObject({ serve: { studio: false } });
    expect(body).not.toHaveProperty("scale");
  });
});
