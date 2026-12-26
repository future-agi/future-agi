import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { deploymentCreateRequest as shownRequest } from "../../code/deploymentRequests";
import DeploymentNewPage from "../DeploymentNewPage";
import { detailView, realApi, renderDeployments, summaryOf } from "./helpers";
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
// Tracing that is on needs a project; the page picks the first one by itself.
vi.mock("../api/observeProjectsApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useObserveProjects: () => ({
    data: [{ id: "proj-1", name: "first-project" }],
    isLoading: false,
  }),
}));
// The real function, watched: "Show as code" shows what it returns.
vi.mock("../../code/deploymentRequests", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    deploymentCreateRequest: vi.fn(real.deploymentCreateRequest),
  };
});

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});
afterEach(() => {
  shownRequest.mockClear();
});

const BROKEN = [500, { error: { code: "internal", message: "Broken." } }];
const KEPT = "Stays as this deployment has it now";

/** An engine whose workspace has these deployments; it records every create. */
function engineWith(...details) {
  const creates = [];
  const state = { details, list: null, create: null };
  const { api } = realApi((route, init = {}) => {
    if (route === "/workspace/deployments" && init.method === "POST") {
      creates.push({
        key: new Headers(init.headers).get("Idempotency-Key"),
        body: JSON.parse(init.body),
      });
      return (
        state.create || [
          202,
          { deployment: detailView({ status: "queued", revision: 3 }) },
        ]
      );
    }
    if (route === "/workspace/deployments")
      return state.list || [200, { deployments: state.details.map(summaryOf) }];
    if (route === "/workspace/credentials") return [200, { credentials: [] }];
    if (route.startsWith("/workspace/deployments/")) return [200, detailView()];
    return [404, { error: { code: "not_found", message: "Not found." } }];
  });
  api.logs = vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) }));
  return { api, creates, state };
}

/** Opens New deployment, runs `first` on Source and goes on to Settings. */
async function openSettings(engine, first) {
  const view = renderDeployments(<DeploymentNewPage />, {
    api: engine.api,
    route: "/dashboard/deployments/new",
  });
  await screen.findByTestId("sample-use");
  await first?.();
  await userEvent.click(screen.getByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await next();
  return view;
}

const next = () => userEvent.click(screen.getByTestId("wizard-continue"));
const review = () => screen.getByTestId("deploy-review");
const flip = () => userEvent.click(screen.getByTestId("tracing-enable-switch"));

async function typeName(name) {
  const field = screen.getByTestId("deployment-name");
  await userEvent.clear(field);
  await userEvent.type(field, name);
}

async function deploy(engine) {
  await userEvent.click(screen.getByTestId("deploy-submit"));
  await waitFor(() => expect(engine.creates).toHaveLength(1));
  return engine.creates[0].body;
}

describe("Deploying again under the name of an existing deployment", () => {
  it("leaves its tracing setting out of the request when nobody touched it", async () => {
    const engine = engineWith(detailView());
    await openSettings(engine);
    await typeName("greeter");
    expect(await screen.findByTestId("tracing-kept-note")).toHaveTextContent(
      "greeter already exists and keeps the tracing setting it has now",
    );
    await next();
    expect(review()).toHaveTextContent(KEPT);
    expect(review()).not.toHaveTextContent("zero-retention");

    await userEvent.click(screen.getByTestId("show-as-code"));
    const shown = shownRequest.mock.results.at(-1).value;
    const body = await deploy(engine);
    expect(body.name).toBe("greeter");
    // EE keeps the stored setting of a create that has none.
    expect(body).not.toHaveProperty("observe");
    expect(body.env).toEqual({});
    expect(shown.json).toEqual(body);
  });

  it.each([
    ["on", 1, { enabled: true, captureContent: true }],
    ["off", 2, { enabled: false, captureContent: false }],
  ])("sends %s when the person chose it", async (_word, clicks, observe) => {
    const engine = engineWith(detailView());
    await openSettings(engine);
    await typeName("greeter");
    for (let i = 0; i < clicks; i += 1) await flip();
    expect(screen.queryByTestId("tracing-kept-note")).toBeNull();
    await next();
    expect(review()).not.toHaveTextContent(KEPT);
    expect((await deploy(engine)).observe).toEqual(observe);
  });

  it("sends the choice made on the Source step", async () => {
    const engine = engineWith(detailView());
    await openSettings(engine, () =>
      userEvent.click(screen.getByTestId("preflight-tracing-checkbox")),
    );
    await typeName("greeter");
    await next();
    expect((await deploy(engine)).observe).toEqual({
      enabled: true,
      captureContent: true,
    });
  });
});

describe("Deploying under a new name", () => {
  it("still sends tracing off, also after the name of an existing deployment", async () => {
    const engine = engineWith(detailView());
    await openSettings(engine);
    await typeName("greeter");
    await screen.findByTestId("tracing-kept-note");
    await userEvent.type(screen.getByTestId("deployment-name"), "-two");
    expect(screen.queryByTestId("tracing-kept-note")).toBeNull();
    await next();
    expect(review()).toHaveTextContent("Off ($0 zero-retention)");
    expect((await deploy(engine)).observe).toEqual({
      enabled: false,
      captureContent: false,
    });
  });

  it("repeats the same request when the answer was lost and the name is in use since", async () => {
    const engine = engineWith();
    const { queryClient } = await openSettings(engine);
    await typeName("greeter");
    await next();
    engine.state.create = [
      503,
      { error: { code: "unavailable", message: "Try again." } },
    ];
    await userEvent.click(screen.getByTestId("deploy-submit"));
    await screen.findByTestId("deploy-error", {}, { timeout: 5000 });
    const before = engine.creates.length;

    engine.state.details = [detailView()];
    engine.state.create = null;
    await queryClient.invalidateQueries();
    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(engine.creates).toHaveLength(before + 1));
    expect(engine.creates.at(-1)).toEqual(engine.creates[0]);
    expect(engine.creates[0].key).toBeTruthy();
  });
});

describe("When the deployments of the workspace could not be read", () => {
  it("does not take the name for a new one", async () => {
    const engine = engineWith(detailView());
    engine.state.list = BROKEN;
    const { queryClient } = await openSettings(engine);
    await typeName("greeter");
    expect(
      await screen.findByTestId(
        "deployment-error-state",
        {},
        { timeout: 9000 },
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();

    engine.state.list = null;
    await queryClient.refetchQueries();
    expect(await screen.findByTestId("tracing-kept-note")).toBeInTheDocument();
    expect(screen.getByTestId("wizard-continue")).toBeEnabled();
  }, 15000);
});
