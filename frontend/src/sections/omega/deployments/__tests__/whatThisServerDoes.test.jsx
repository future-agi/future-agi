import React from "react";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import { TRACES_NOT_SENT } from "../lib/observeState";
import SourceStep from "../new/SourceStep";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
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

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});

const PROMISE = /every call is recorded in the Observe project/;

/** The page of a new deployment on a server that says `limits`. */
async function openNew(limits) {
  renderDeployments(<DeploymentNewPage />, {
    api: fakeApi({
      list: vi.fn(async () => []),
      limits: vi.fn(async () => limits),
    }),
    route: "/dashboard/deployments/new",
  });
  return screen.findByTestId("preflight-tracing-checkbox");
}

const toSettings = async () => {
  await userEvent.click(screen.getByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await userEvent.click(screen.getByTestId("wizard-continue"));
  return screen.findByTestId("tracing-enable-switch");
};

describe("traces on a server that sends none", () => {
  it("cannot be turned on, and the page says why instead of promising a project", async () => {
    const box = await openNew({ sendsTraces: false });
    expect(
      await screen.findByTestId("preflight-tracing-not-sent"),
    ).toHaveTextContent(TRACES_NOT_SENT);
    expect(box).toBeDisabled();
    const toggle = await toSettings();
    expect(toggle).toBeDisabled();
    expect(toggle).not.toBeChecked();
    const field = screen.getByTestId("tracing-field");
    expect(field).toHaveTextContent(TRACES_NOT_SENT);
    expect(field).not.toHaveTextContent(PROMISE);
  });

  it.each([
    ["sends them", { sendsTraces: true }],
    ["does not say it, as an older one", {}],
  ])("are offered as before where the server %s", async (_name, limits) => {
    const box = await openNew(limits);
    expect(box).toBeEnabled();
    expect(await toSettings()).toBeEnabled();
    expect(screen.getByTestId("tracing-field")).toHaveTextContent(PROMISE);
    expect(screen.queryByTestId("tracing-not-sent")).toBeNull();
  });
});

describe("a project with packages where none are installed", () => {
  const bundle = {
    source: "archive",
    manifest: { name: "desk", entries: [{ id: "order" }] },
    files: [{ path: "omega.studio.json", size: 1 }],
    excluded: [],
    size: 1,
    sha256: "a".repeat(64),
    packages: ["date-fns", "zod"],
  };
  const open = (props) =>
    renderDeployments(
      <SourceStep bundle={bundle} onBundle={() => {}} {...props} />,
      { route: "/dashboard/deployments/new" },
    );

  it("is told so with the project, before anything else is filled in", async () => {
    open({ installsPackages: false });
    expect(screen.getByTestId("no-packages-note")).toBeVisible();
    expect(screen.getByTestId("source-needs-packages")).toHaveTextContent(
      "This server adds no packages, and package.json names date-fns, zod. A deploy of this project will be refused, with a lockfile too.",
    );
  });

  it.each([
    ["the server installs them", { installsPackages: true }],
    ["the server does not say it", {}],
    [
      "the project needs none",
      { installsPackages: false, bundle: { ...bundle, packages: [] } },
    ],
  ])("is not warned when %s", (_name, props) => {
    open(props);
    expect(screen.queryByTestId("source-needs-packages")).toBeNull();
  });
});

describe("a person who may not deploy", () => {
  it("reads it on every step, not only as a grey button at the end", async () => {
    auth.role = "Member";
    await openNew({});
    const said = () => screen.getByTestId("deploy-needs-admin");
    expect(said()).toHaveTextContent(
      "Only workspace owners and admins can deploy. Ask one of them to deploy this project.",
    );
    await toSettings();
    expect(said()).toBeVisible();
    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(said()).toBeVisible();
    expect(screen.getByTestId("deploy-submit")).toBeDisabled();
  });

  it("an owner is told nothing", async () => {
    await openNew({});
    expect(screen.queryByTestId("deploy-needs-admin")).toBeNull();
  });
});

describe("a version of a deployment whose traces go nowhere", () => {
  it("can have its tracing turned off, and the review names no project for it", async () => {
    const detail = detailView({
      redeploy: { keepEnv: true },
      observe: {
        projectName: "deploy/greeter",
        enabled: true,
        captureContent: true,
        relay: "on",
        projectId: null,
        link: "off",
      },
    });
    // An older server: the detail of the deployment says it, the limits do not.
    renderDeployments(<DeploymentNewPage />, {
      api: fakeApi({
        get: vi.fn(async () => detail),
        limits: vi.fn(async () => ({})),
      }),
      route: `/dashboard/deployments/new?deployment=${ID}`,
    });
    await screen.findByTestId("preflight-tracing-checkbox");
    const toggle = await toSettings();
    expect(toggle).toBeChecked();
    expect(toggle).toBeEnabled();
    expect(screen.getByTestId("tracing-field")).toHaveTextContent(
      TRACES_NOT_SENT,
    );
    await userEvent.click(screen.getByTestId("wizard-continue"));
    const review = await screen.findByTestId("deploy-review");
    expect(review).toHaveTextContent(
      "On, but this server does not send deployment traces to Observe",
    );
    expect(review).not.toHaveTextContent("deploy/greeter");
  });
});
