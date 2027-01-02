import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { deploymentCreateRequest } from "../../code/deploymentRequests";
import { MANAGER } from "../../code/__tests__/every-request";
import DeploymentNewPage from "../DeploymentNewPage";
import { createBody } from "../api/deploymentsApi";
import {
  deployInput,
  formSettings,
  noEdits,
  recordEdits,
  redeployBase,
} from "../lib/redeploy";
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

const MASK = "[redacted]";
const LINK = `/dashboard/deployments/new?deployment=${ID}`;
const NEW = "/dashboard/deployments/new";
const SECRET = {
  id: "cred_1",
  name: "OPENAI_API_KEY",
  status: "active",
};

/** A running deployment with every setting this page can lose, as EE shows it. */
const running = (overrides = {}, revision = {}) =>
  detailView({
    redeploy: { keepEnv: true },
    scale: { min: 1, max: 3, generation: 4 },
    observe: {
      projectName: "deploy/greeter",
      enabled: true,
      captureContent: false,
      relay: "on",
      appliesFromRevision: 1,
    },
    revisions: [
      revisionView(2, {
        status: "live",
        env: { STORE_REGION: MASK, FOO: MASK },
        secretRefs: ["OPENAI_API_KEY"],
        studio: true,
        ...revision,
      }),
    ],
    ...overrides,
  });

/** The real client over a small engine that records every create. */
function engineWith(detail, answers = {}) {
  const creates = [];
  const idempotencyKeys = [];
  const state = { detail, answers };
  const { api } = realApi((route, init = {}) => {
    const method = String(init.method || "GET").toUpperCase();
    if (route === "/workspace/deployments" && method === "POST") {
      creates.push(JSON.parse(init.body));
      idempotencyKeys.push(new Headers(init.headers).get("Idempotency-Key"));
      if (state.answers.create) return state.answers.create;
      return [202, { ...(state.detail ?? detailView()), status: "queued", revision: 3 }];
    }
    if (route === "/workspace/deployments")
      return (
        state.answers.list || [
          200,
          { deployments: state.detail ? [summaryOf(state.detail)] : [] },
        ]
      );
    if (route === "/workspace/credentials")
      return [200, { credentials: [SECRET] }];
    if (route === `/workspace/deployments/${ID}`)
      return state.answers.detail || [200, state.detail];
    return [404, { error: { code: "not_found", message: "Not found." } }];
  });
  api.logs = vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) }));
  return { api, creates, idempotencyKeys, state };
}

async function openSettings(engine, route) {
  const view = renderDeployments(<DeploymentNewPage />, {
    api: engine.api,
    route,
  });
  await userEvent.click(await screen.findByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await userEvent.click(screen.getByTestId("wizard-continue"));
  await screen.findByTestId("wizard-step-settings");
  return view;
}

async function typeName(name) {
  const field = screen.getByTestId("deployment-name");
  await userEvent.clear(field);
  await userEvent.type(field, name);
}

const next = () => userEvent.click(screen.getByTestId("wizard-continue"));
const press = (name) => userEvent.click(screen.getByRole("button", { name }));

async function deploy(engine) {
  await userEvent.click(screen.getByTestId("deploy-submit"));
  await waitFor(() => expect(engine.creates).toHaveLength(1));
  expect(JSON.stringify(engine.creates[0])).not.toContain(MASK);
  return engine.creates[0];
}

const review = () => screen.getByTestId("deploy-review");
const variable = (name) => screen.getByTestId(`existing-variable-${name}`);

describe("A redeploy keeps every setting the person does not change", () => {
  // The two ways in: the page's link, and typing a name that is in use.
  const waysIn = [
    ["the link", async (engine) => openSettings(engine, LINK)],
    [
      "the name of an existing deployment",
      async (engine) => {
        await openSettings(engine, NEW);
        await typeName("greeter");
        await screen.findByTestId("redeploy-notice");
      },
    ],
  ];

  it.each(waysIn)("untouched, through %s", async (_way, open) => {
    const engine = engineWith(running());
    await open(engine);

    expect(variable("STORE_REGION")).toHaveTextContent("keeps its value");
    expect(variable("FOO")).toHaveTextContent("keeps its value");
    expect(screen.queryByDisplayValue(MASK)).toBeNull();
    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(1);
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(3);
    expect(screen.getByTestId("tracing-enable-switch")).toBeChecked();
    expect(screen.getByLabelText("Serve the Studio page")).toBeChecked();
    expect(await screen.findByLabelText("Secret OPENAI_API_KEY")).toBeChecked();

    await next();
    const kept = within(review()).getAllByTestId("review-kept");
    expect(kept.map((line) => line.textContent)).toEqual([
      "Kept: STORE_REGION, FOO",
      "Kept: OPENAI_API_KEY",
    ]);
    expect(review()).not.toHaveTextContent("Removed");
    expect(review()).toHaveTextContent(/1–3 replicas.*stays as it is/);

    const body = await deploy(engine);
    expect(body).toMatchObject({
      name: "greeter",
      env: {},
      keepEnv: ["FOO", "STORE_REGION"],
      secretRefs: ["OPENAI_API_KEY"],
      serve: { studio: true },
    });
    // The engine keeps these by itself; a value sent here could only be a guess.
    expect(body).not.toHaveProperty("scale");
    expect(body).not.toHaveProperty("observe");
  });

  it("lists what is new, changed, kept and removed, and sends exactly that", async () => {
    const engine = engineWith(
      running({}, { env: { STORE_REGION: MASK, FOO: MASK, OLD: MASK } }),
    );
    await openSettings(engine, LINK);

    await press("Change STORE_REGION");
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();
    await userEvent.type(
      screen.getByLabelText("Value of STORE_REGION"),
      "us-east",
    );
    await press("Remove OLD");
    expect(variable("OLD")).toHaveTextContent("will be removed");
    await userEvent.click(screen.getByTestId("add-env"));
    await userEvent.type(screen.getByLabelText("Variable 1 name"), "ADDED");
    await userEvent.type(screen.getByLabelText("Variable 1 value"), "1");
    await next();

    const line = (kind) =>
      within(review()).getAllByTestId(`review-${kind}`)[0].textContent;
    expect(line("added")).toBe("New: ADDED");
    expect(line("changed")).toBe("Changed: STORE_REGION");
    expect(line("kept")).toBe("Kept: FOO");
    expect(line("removed")).toBe("Removed: OLD");
    // Its traces keep going to its own project; no other one is named.
    expect(review()).toHaveTextContent(
      "On → deploy/greeter · without inputs and outputs · stays as it is",
    );

    const body = await deploy(engine);
    expect(body.env).toEqual({ STORE_REGION: "us-east", ADDED: "1" });
    expect(body.keepEnv).toEqual(["FOO"]);
  });

  it("goes back to the old value, and takes a removal back", async () => {
    const engine = engineWith(running());
    await openSettings(engine, LINK);
    await press("Change FOO");
    await userEvent.type(screen.getByLabelText("Value of FOO"), "x");
    await press("Keep the old value of FOO");
    await press("Remove STORE_REGION");
    await press("Undo removing STORE_REGION");
    await next();
    const body = await deploy(engine);
    expect(body.env).toEqual({});
    expect(body.keepEnv).toEqual(["FOO", "STORE_REGION"]);
  });

  it("says that it keeps none when the person removes every variable", async () => {
    const engine = engineWith(running());
    await openSettings(engine, LINK);
    await press("Remove STORE_REGION");
    await press("Remove FOO");
    await next();
    // Left out, the list would mean that a shared group's variables stay.
    expect((await deploy(engine)).keepEnv).toEqual([]);
  });

  it("sends the replica limits only when the person changes them", async () => {
    const engine = engineWith(running());
    await openSettings(engine, LINK);
    fireEvent.change(screen.getByTestId("scaling-max-replicas"), {
      target: { value: "4" },
    });
    await next();
    expect(review()).toHaveTextContent(/1–4 replicas.*changed, was 1–3/);
    const body = await deploy(engine);
    expect(body.scale).toEqual({ min: 1, max: 4 });
    expect(body).not.toHaveProperty("observe");
  });

  it("sends no replica limits to a server that reports none", async () => {
    const engine = engineWith(running({ scale: undefined }));
    await openSettings(engine, LINK);
    await next();
    expect(review()).toHaveTextContent("ScalingStays as it is");
    expect(await deploy(engine)).not.toHaveProperty("scale");
  });

  it("forgets the other deployment's settings once the name is a new one", async () => {
    const engine = engineWith(running());
    await openSettings(engine, NEW);
    await typeName("greeter");
    await screen.findByTestId("existing-variables");
    await userEvent.type(screen.getByTestId("deployment-name"), "-two");
    expect(screen.queryByTestId("existing-variables")).toBeNull();
    expect(
      await screen.findByLabelText("Secret OPENAI_API_KEY"),
    ).not.toBeChecked();
    await next();
    expect(review()).not.toHaveTextContent("Kept");
    const body = await deploy(engine);
    expect(body).toMatchObject({
      name: "greeter-two",
      env: {},
      secretRefs: [],
      serve: { studio: false },
      observe: { enabled: false, captureContent: false },
    });
    expect(body).not.toHaveProperty("keepEnv");
  });

  it("refuses the hidden-value text as a value", async () => {
    const engine = engineWith(running());
    await openSettings(engine, LINK);
    await press("Change FOO");
    await userEvent.type(screen.getByLabelText("Value of FOO"), "[[redacted]");
    expect(screen.getByLabelText("Value of FOO")).toHaveValue(MASK);
    expect(variable("FOO")).toHaveTextContent("Type the real one.");
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();
  });
});

describe("An engine that cannot keep variable values", () => {
  const older = (overrides, revision) =>
    running({ redeploy: undefined, ...overrides }, revision);

  it("names the variables that would be lost and waits for a value or a removal", async () => {
    const engine = engineWith(older({}, { size: "medium" }));
    await openSettings(engine, NEW);
    await typeName("greeter");
    expect(await screen.findByTestId("variables-not-kept")).toHaveTextContent(
      "greeter loses STORE_REGION, FOO",
    );
    expect(screen.queryByDisplayValue(MASK)).toBeNull();
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();

    await userEvent.type(
      screen.getByLabelText("Value of STORE_REGION"),
      "eu-west",
    );
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();
    await press("Remove FOO");
    await next();
    expect(review()).toHaveTextContent("Typed again: STORE_REGION");
    expect(review()).toHaveTextContent("Removed: FOO");

    const body = await deploy(engine);
    expect(body.env).toEqual({ STORE_REGION: "eu-west" });
    // This engine refuses a field it does not know.
    expect(body).not.toHaveProperty("keepEnv");
    // It would also drop the size class, which its detail does show.
    expect(body.size).toBe("medium");
  });

  it("does not ask for the two variables this form once added by itself", async () => {
    const engine = engineWith(
      older({}, { env: { FI_TRACING_ENABLED: MASK, FI_SAMPLE_RATE: MASK } }),
    );
    await openSettings(engine, LINK);
    expect(screen.queryByTestId("variables-not-kept")).toBeNull();
    await next();
    expect(review()).toHaveTextContent(
      "Removed: FI_TRACING_ENABLED, FI_SAMPLE_RATE",
    );
    expect((await deploy(engine)).env).toEqual({});
  });
});

describe("When the page cannot tell what a redeploy would replace", () => {
  it("does not deploy over a deployment whose settings could not be read", async () => {
    const engine = engineWith(running(), {
      detail: [500, { error: { code: "internal", message: "Broken." } }],
    });
    await openSettings(engine, NEW);
    await typeName("greeter");
    expect(await screen.findByTestId("name-lookup-failed")).toHaveTextContent(
      "The settings of greeter could not be read",
    );
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();

    engine.state.answers.detail = null;
    await press("Try again");
    expect(await screen.findByTestId("redeploy-notice")).toBeInTheDocument();
    expect(variable("FOO")).toHaveTextContent("keeps its value");
  });

  it("does not take a name for new when the deployments could not be read", async () => {
    const engine = engineWith(running(), {
      list: [500, { error: { code: "internal", message: "Broken." } }],
    });
    await openSettings(engine, NEW);
    await typeName("greeter");
    expect(await screen.findByTestId("name-lookup-failed")).toBeInTheDocument();
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();
  });

  it("says so when another version appears after the review opened", async () => {
    const engine = engineWith(running(), {
      create: [
        409,
        { error: { code: "env_changed", message: "The variables changed." } },
      ],
    });
    const { queryClient } = await openSettings(engine, LINK);
    await next();
    engine.state.detail = running({
      liveRevision: 3,
      revisions: [revisionView(3, { status: "live", env: { BAR: MASK } })],
    });
    await queryClient.invalidateQueries();
    expect(await screen.findByTestId("review-outdated")).toBeInTheDocument();
    expect(screen.getByTestId("deploy-submit")).toBeDisabled();
    // The review still shows what it was opened with, never a mix of the two.
    expect(review()).toHaveTextContent("Kept: STORE_REGION, FOO");

    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(variable("BAR")).toHaveTextContent("keeps its value");
    expect(screen.queryByTestId("existing-variable-FOO")).toBeNull();
  });

  it("repeats the same request when the answer was lost and the name is in use since", async () => {
    const engine = engineWith(null, {
      create: [
        503,
        { error: { code: "unavailable", message: "Try again." } },
      ],
    });
    const { queryClient } = await openSettings(engine, NEW);
    await typeName("greeter");
    await next();
    await userEvent.click(screen.getByTestId("deploy-submit"));
    await screen.findByTestId("deploy-error", {}, { timeout: 5000 });
    const before = engine.creates.length;

    engine.state.detail = running();
    engine.state.answers.create = null;
    await queryClient.invalidateQueries();
    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(engine.creates).toHaveLength(before + 1));
    expect(engine.creates.at(-1)).toEqual(engine.creates[0]);
    expect(engine.idempotencyKeys[0]).toBeTruthy();
    expect(engine.idempotencyKeys.at(-1)).toBe(engine.idempotencyKeys[0]);
  });
});

describe("The redeploy form's rules", () => {
  const BUNDLE = {
    sha256: "a".repeat(64),
    contentSha256: "b".repeat(64),
    size: 3,
    archive: new Uint8Array([1, 2, 3]),
    manifest: { name: "greeter" },
  };
  const form = (edits, base) => {
    const settings = formSettings(edits, base, "enterprise");
    const checks = settingsProblems({ ...settings, plan: "enterprise" });
    return { settings, checks };
  };

  it("adds a secret picked before the name was known to the deployment's own", () => {
    const empty = form(noEdits("g"), null).settings;
    const edits = recordEdits(noEdits("g"), empty, {
      ...empty,
      name: "greeter",
      secretRefs: ["EXTRA_KEY"],
    });
    const { settings } = form(edits, redeployBase(running()));
    expect(settings.secretRefs).toEqual(["EXTRA_KEY", "OPENAI_API_KEY"]);
  });

  it("ignores choices made for another deployment's variables", () => {
    const base = redeployBase(running());
    const { settings } = form(noEdits("greeter"), base);
    const edits = recordEdits(noEdits("greeter"), settings, {
      ...settings,
      variables: settings.variables.map((v) => ({ ...v, choice: "remove" })),
    });
    expect(form(edits, base).checks.keepEnv).toEqual([]);
    const other = { ...base, id: "dep-other" };
    expect(form(edits, other).checks.keepEnv).toEqual(["STORE_REGION", "FOO"]);
  });

  it("lets a typed row of the same name win over the kept value", () => {
    const edits = {
      ...noEdits("greeter"),
      rows: [{ key: "FOO", value: "typed" }],
    };
    const { checks } = form(edits, redeployBase(running()));
    expect(checks.ok).toBe(true);
    expect(checks.env).toEqual({ FOO: "typed" });
    expect(checks.keepEnv).toEqual(["STORE_REGION"]);
  });

  it("refuses a variable that is also picked as a secret, kept or not", () => {
    const base = redeployBase(running({}, { env: { OPENAI_API_KEY: MASK } }));
    const { checks } = form(noEdits("greeter"), base);
    expect(checks.ok).toBe(false);
    expect(checks.variableProblems.OPENAI_API_KEY).toMatch(/also picked/);
  });

  it("starts from the newest version when none is live", () => {
    const base = redeployBase(
      running({
        liveRevision: null,
        revisions: [
          revisionView(5, { status: "failed", env: { NEWEST: MASK } }),
          revisionView(4, { status: "failed", env: { OLDER: MASK } }),
        ],
      }),
    );
    expect(base.envNames).toEqual(["NEWEST"]);
  });

  it.each([
    ["a new name", null],
    ["an engine that keeps values", redeployBase(running())],
    [
      "an older engine",
      redeployBase(running({ redeploy: undefined }, { env: {} })),
    ],
  ])("shows as code what Deploy sends: %s", (_case, base) => {
    const { settings, checks } = form(noEdits("greeter"), base);
    expect(checks.ok).toBe(true);
    const shown = deploymentCreateRequest(
      { bundle: BUNDLE, settings, checks },
      MANAGER,
    );
    const sent = createBody(deployInput({ bundle: BUNDLE, settings, checks }));
    expect(shown.json).toEqual(sent);
    expect(Object.hasOwn(sent, "keepEnv")).toBe(base?.keepsEnv === true);
  });
});
