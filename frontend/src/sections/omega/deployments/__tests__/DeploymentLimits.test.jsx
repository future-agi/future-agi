import { focusManager } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import { envNameProblem } from "../lib/envNames";
import { ENV_TOTAL_BYTES, envSizeProblem } from "../lib/envSize";
import { replicaCapOf } from "../lib/scalingTracing";
import { referenceableSecrets, secretRefsProblem } from "../lib/settingsForm";
import {
  ID,
  detailView,
  questionIsRead,
  realApi,
  renderDeployments,
  revisionView,
  summaryOf,
} from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Owner" }));
const plan = vi.hoisted(() => ({ current: null }));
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
  useDeploymentPlan: () => plan.current,
}));

beforeEach(() => {
  plan.current = null;
  Object.assign(session, { state: "ready", code: null, message: null });
});
afterEach(() => {
  focusManager.setFocused(undefined);
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const NEW = "/dashboard/deployments/new";
const KB = 1024;

/** What every server answers about the plan, beside its own limits. */
const PLAN_TABLE = { plan: "developer", limits: { maxReplicas: 2 } };

/** What a server says to the app when its list of paths does not have this one. */
const NOT_OFFERED = [
  403,
  {
    error: "host_delegation_scope_denied",
    reason: "route_not_in_manifest",
    code: "host_delegation_scope_denied",
    message: "The presented credential may not perform this operation.",
  },
];

/**
 * The real client over an engine that says its `limits`, or says nothing: for a
 * new deployment beside the plan's table, for an existing one in its detail.
 * `state.limits` changes both later; `silent` leaves out one of them, and
 * `state.refused` is the whole answer about a new one, `asked` how often it was
 * asked.
 */
function engineWith({ limits, refusal, detail, silent, refused } = {}) {
  const creates = [];
  const state = { limits, refused, asked: 0 };
  const { api } = realApi((route, init = {}) => {
    const method = String(init.method || "GET").toUpperCase();
    if (route === "/workspace/deployments" && method === "POST") {
      creates.push(JSON.parse(init.body));
      return refusal || [202, detailView({ status: "queued", revision: 1 })];
    }
    if (route === "/workspace/deployments")
      return [200, { deployments: detail ? [summaryOf(detail)] : [] }];
    const said = (name, where) =>
      state.limits && silent !== where ? { [name]: state.limits } : {};
    if (route === "/workspace/deployments/limits") {
      state.asked += 1;
      return (
        state.refused || [200, { ...PLAN_TABLE, ...said("server", "answer") }]
      );
    }
    if (route === `/workspace/deployments/${ID}` && detail)
      return [200, { ...detail, ...said("limits", "detail") }];
    if (route === "/workspace/credentials") return [200, { credentials: [] }];
    return [404, { error: { code: "not_found", message: "Not found." } }];
  });
  api.logs = vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) }));
  return { api, creates, state };
}

async function openSettings(engine, route = NEW) {
  const view = renderDeployments(<DeploymentNewPage />, {
    api: engine.api,
    route,
  });
  await userEvent.click(await screen.findByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await userEvent.click(screen.getByTestId("wizard-continue"));
  await screen.findByTestId("scaling-controls-section");
  return view;
}

const next = () => screen.getByTestId("wizard-continue");
const maxBox = () => screen.getByTestId("scaling-max-replicas");
const type = (box, value) => fireEvent.change(box, { target: { value } });

async function addVariable(index, name, value) {
  await userEvent.click(screen.getByTestId("add-env"));
  type(screen.getByLabelText(`Variable ${index} name`), name);
  type(screen.getByLabelText(`Variable ${index} value`), value);
}

/** `lowers`: the new version may have fewer replicas, which is asked first. */
async function deploy(engine, { lowers = false } = {}) {
  await userEvent.click(next());
  await userEvent.click(screen.getByTestId("deploy-submit"));
  if (lowers) {
    const yes = { name: "Deploy and lower the maximum" };
    const button = await screen.findByRole("button", yes);
    questionIsRead();
    await userEvent.click(button);
  }
  await waitFor(() => expect(engine.creates).toHaveLength(1));
  return engine.creates[0];
}

describe("How many replicas the form allows", () => {
  it("takes the lower of the server's limit and the plan's, and says whose it is", () => {
    expect(replicaCapOf({ limit: 4, plan: null })).toMatchObject({
      cap: 4,
      from: "server",
    });
    expect(replicaCapOf({ limit: 4, plan: "business" }).cap).toBe(4);
    expect(replicaCapOf({ limit: 16, plan: "enterprise" }).cap).toBe(16);
    expect(replicaCapOf({ limit: 16, plan: "team" })).toMatchObject({
      cap: 10,
      from: "plan",
    });
    expect(replicaCapOf({ limit: undefined, plan: null })).toEqual({
      off: false,
      cap: null,
      from: null,
    });
    expect(replicaCapOf({ limit: null, plan: "team" }).off).toBe(true);
  });

  it.each([
    ["it answers with the plan's table only", undefined],
    ["it does not offer that answer to the app", NOT_OFFERED],
  ])(
    "sets no limit of its own when neither the server nor a plan names one: %s",
    async (_case, refused) => {
      const engine = engineWith({ refused });
      await openSettings(engine);

      // What the server gives a deployment that asks for nothing.
      expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(1);
      expect(maxBox()).toHaveValue(1);
      type(maxBox(), "7");
      expect(screen.queryByText(/plan cap/i)).toBeNull();
      expect(next()).toBeEnabled();

      expect((await deploy(engine)).scale).toEqual({ min: 1, max: 7 });
    },
  );

  it("leaves scaling out of an untouched request there, so a small server takes it", async () => {
    const engine = engineWith();
    await openSettings(engine);
    await userEvent.click(next());
    expect(screen.getByTestId("deploy-review")).toHaveTextContent(
      "1 replica · always on",
    );
    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(engine.creates).toHaveLength(1));
    expect(engine.creates[0]).not.toHaveProperty("scale");
  });

  it("holds the form to the server's limit and names it", async () => {
    const engine = engineWith({ limits: { maxReplicas: 3 } });
    await openSettings(engine);
    await waitFor(() => expect(maxBox()).toHaveValue(3));
    expect(screen.getByText("This server allows up to 3")).toBeInTheDocument();

    type(maxBox(), "4");
    expect(
      screen.getByText("This server allows at most 3 replicas."),
    ).toBeInTheDocument();
    expect(next()).toBeDisabled();

    type(maxBox(), "3");
    expect((await deploy(engine)).scale).toEqual({ min: 0, max: 3 });
  });

  it("reads an existing deployment's limits from its detail, and a new name's from the server", async () => {
    const engine = engineWith({
      limits: { maxReplicas: 3, limitedBy: "server" },
      detail: detailView({ redeploy: { keepEnv: true } }),
      silent: "answer",
    });
    await openSettings(engine);
    expect(screen.queryByText(/This server allows/)).toBeNull();
    type(screen.getByLabelText("Deployment name"), detailView().name);
    expect(
      await screen.findByText("This server allows up to 3"),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "a limit the detail does not name comes from the server's own answer",
      { envTotalBytes: 100 * KB },
      "This server allows up to 3",
    ],
    [
      "no scaling in the detail counts, whatever that answer says",
      { maxReplicas: null },
      "Scaling is not set up on this server",
    ],
  ])(
    "reads an existing deployment's limits one by one: %s",
    async (_case, own, text) => {
      const engine = engineWith({
        limits: { maxReplicas: 3 },
        detail: detailView({ redeploy: { keepEnv: true }, limits: own }),
        silent: "detail",
      });
      await openSettings(engine, `${NEW}?deployment=${ID}`);
      expect(
        await screen.findByText(text, { exact: false }),
      ).toBeInTheDocument();
    },
  );

  describe("of an old deployment that kept 8 replicas", () => {
    const kept = (limits) =>
      detailView({
        redeploy: { keepEnv: true },
        scale: { min: 1, max: 8, generation: 3 },
        limits,
      });
    const openIt = async (limits, saidForNew) => {
      const engine = engineWith({
        limits: saidForNew,
        detail: kept(limits),
        silent: "detail",
      });
      await openSettings(engine, `${NEW}?deployment=${ID}`);
      await waitFor(() => expect(maxBox()).toHaveValue(8));
      return engine;
    };

    it.each([
      ["the plan", "plan", 8, "This deployment may have"],
      ["the server's own limit", "server", 3, "This server allows"],
    ])(
      "takes the number that the server gives for it, with %s as the reason",
      async (_case, limitedBy, max, who) => {
        // The plan that the page reads is smaller, and does not count here.
        plan.current = "developer";
        const engine = await openIt({ maxReplicas: max, limitedBy });
        expect(maxBox()).toHaveAccessibleDescription(`${who} up to ${max}`);
        type(maxBox(), String(max + 1));
        expect(maxBox()).toHaveAccessibleDescription(
          `${who} at most ${max} replicas.`,
        );
        expect(next()).toBeDisabled();
        type(maxBox(), "3");
        const sent = await deploy(engine, { lowers: true });
        expect(sent.scale).toMatchObject({ max: 3 });
      },
    );

    it("does not take a number without that word for the server's limit", async () => {
      const engine = await openIt({ maxReplicas: 2 });
      expect(maxBox()).toHaveAccessibleDescription(
        "The server checks this number when you send it.",
      );
      type(maxBox(), "6");
      expect(maxBox()).toHaveAttribute("aria-invalid", "false");
      const sent = await deploy(engine, { lowers: true });
      expect(sent.scale).toMatchObject({ max: 6 });
    });

    it("holds it to what the server says for all, when its detail has only a number", async () => {
      await openIt({ maxReplicas: 2 }, { maxReplicas: 4 });
      type(maxBox(), "5");
      expect(maxBox()).toHaveAccessibleDescription(
        "This server allows at most 4 replicas.",
      );
      expect(next()).toBeDisabled();
      type(maxBox(), "4");
      expect(next()).toBeEnabled();
    });
  });

  const KNOWS_NO_PATH = [404, { error: "not_found" }];
  const comeBack = async (queryClient) => {
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
  };

  it.each([
    ["the path is not offered to the app", NOT_OFFERED, 1],
    ["the server does not know the path", KNOWS_NO_PATH, 1],
    [
      "but does after another refusal",
      [NOT_OFFERED[0], { ...NOT_OFFERED[1], reason: "role_below_floor" }],
      4,
    ],
  ])(
    "does not ask again each time the person comes back to the tab: %s",
    async (_case, refused, asked) => {
      const engine = engineWith({ refused });
      const { queryClient } = await openSettings(engine);
      await waitFor(() => expect(queryClient.isFetching()).toBe(0));
      for (let visit = 0; visit < 3; visit += 1) await comeBack(queryClient);
      expect(engine.state.asked).toBe(asked);
    },
  );

  it.each([
    ["the path is not offered to the app", NOT_OFFERED],
    ["the server does not know the path", KNOWS_NO_PATH],
  ])(
    "keeps a limit it has read when one later read is refused: %s",
    async (_case, refused) => {
      const engine = engineWith({ limits: { maxReplicas: 3 } });
      const { queryClient } = await openSettings(engine);
      const form = () => [
        screen.getByTestId("scaling-min-replicas").value,
        maxBox().value,
        screen.queryByText("This server allows up to 3") !== null,
      ];
      await waitFor(() => expect(form()).toEqual(["0", "3", true]));

      const later = Date.now() + 61_000;
      vi.spyOn(Date, "now").mockImplementation(() => later);
      engine.state.refused = refused;
      await comeBack(queryClient);
      expect(engine.state.asked).toBe(2);
      expect(form()).toEqual(["0", "3", true]);

      // Not kept as an answer: the next return to the tab asks again.
      engine.state.refused = undefined;
      engine.state.limits = { maxReplicas: 2 };
      await comeBack(queryClient);
      expect(engine.state.asked).toBe(3);
      await waitFor(() => expect(maxBox()).toHaveValue(2));
    },
  );

  it("does not take a server that failed for one that sets no limits", async () => {
    const { api } = engineWith({ refused: [500, { error: "failed" }] });
    await expect(api.limits()).rejects.toMatchObject({ status: 500 });
  });

  it("lets a redeploy keep a maximum above the server's limit, but not another one", async () => {
    const engine = engineWith({
      limits: { maxReplicas: 3 },
      detail: detailView({
        redeploy: { keepEnv: true },
        scale: { min: 1, max: 8, generation: 2 },
      }),
    });
    await openSettings(engine, `${NEW}?deployment=${ID}`);
    await screen.findByText("This server allows up to 3");
    expect(maxBox()).toHaveValue(8);
    expect(next()).toBeEnabled();
    type(maxBox(), "6");
    expect(next()).toBeDisabled();
    type(maxBox(), "8");
    // Another minimum sends both numbers, and the server checks the maximum.
    type(screen.getByTestId("scaling-min-replicas"), "2");
    expect(next()).toBeDisabled();
    type(screen.getByTestId("scaling-min-replicas"), "1");
    expect(await deploy(engine)).not.toHaveProperty("scale");
  });

  it("says so where scaling is not set up, and sends none", async () => {
    const engine = engineWith({ limits: { maxReplicas: null } });
    await openSettings(engine);
    await screen.findByTestId("scaling-off");
    expect(screen.queryByTestId("scaling-max-replicas")).toBeNull();
    await userEvent.click(screen.getByLabelText("Serve the Studio page"));
    await userEvent.click(next());
    expect(screen.getByTestId("deploy-review")).toHaveTextContent(
      "One replica that stays on",
    );
    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(engine.creates).toHaveLength(1));
    expect(engine.creates[0]).not.toHaveProperty("scale");
    expect(engine.creates[0].serve).toEqual({ studio: true });
  });

  describe("when the server says that only after the person set the limits", () => {
    const existing = () =>
      detailView({
        redeploy: { keepEnv: true },
        scale: { min: 1, max: 1, generation: 1 },
        observe: { enabled: false, captureContent: false },
        revisions: [revisionView(2, { status: "live", env: {} })],
      });
    const setLimits = () => type(maxBox(), "2");
    // Turning it on raises Min replicas from 0 to 1.
    const useStudio = () =>
      userEvent.click(screen.getByLabelText("Serve the Studio page"));

    it.each([
      ["a new name", null, setLimits],
      ["an existing deployment", existing, setLimits],
      ["the Studio switch under a plan", null, useStudio],
    ])("keeps the form and sends no limits: %s", async (_way, detail, act) => {
      plan.current = act === useStudio ? "team" : null;
      const engine = engineWith({ detail: detail?.() });
      const { queryClient } = await openSettings(
        engine,
        detail ? `${NEW}?deployment=${ID}` : NEW,
      );
      await addVariable(1, "STORE_REGION", "eu-west");
      await act();
      expect(screen.queryByTestId("scaling-off")).toBeNull();

      engine.state.limits = { maxReplicas: null };
      await queryClient.invalidateQueries();
      expect(await screen.findByTestId("scaling-off")).toHaveTextContent(
        "Scaling is not set up on this server",
      );
      expect(screen.getByLabelText("Variable 1 value")).toHaveValue("eu-west");

      await userEvent.click(next());
      expect(screen.getByTestId("deploy-review")).toHaveTextContent(
        "One replica that stays on",
      );
      await userEvent.click(screen.getByTestId("deploy-submit"));
      await waitFor(() => expect(engine.creates).toHaveLength(1));
      expect(engine.creates[0].env).toEqual({ STORE_REGION: "eu-west" });
      expect(engine.creates[0]).not.toHaveProperty("scale");
    });
  });

  it("holds the review to the limits it opened with, and shows the server's reason", async () => {
    const message = "scale must contain integer min and max with max <= 2.";
    const engine = engineWith({
      refusal: [400, { error: { code: "validation", message } }],
    });
    const { queryClient } = await openSettings(engine);
    type(maxBox(), "6");
    await userEvent.click(next());
    const review = screen.getByTestId("deploy-review").textContent;
    expect(review).toContain("1–6 replicas");

    engine.state.limits = { maxReplicas: 2 };
    await queryClient.invalidateQueries();
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(screen.getByTestId("deploy-review").textContent).toBe(review);
    await userEvent.click(screen.getByTestId("deploy-submit"));
    expect(await screen.findByTestId("deploy-error")).toHaveTextContent(
      message,
    );
  });

  const running = () =>
    detailView({
      redeploy: { keepEnv: true },
      scale: { min: 1, max: 1, generation: 1 },
      revisions: [revisionView(2, { status: "live", env: {} })],
    });

  it.each([
    ["a new name", NEW, undefined, undefined],
    ["an existing deployment", `${NEW}?deployment=${ID}`, running(), undefined],
    [
      "an existing deployment whose detail named them before",
      `${NEW}?deployment=${ID}`,
      running(),
      { maxReplicas: 5 },
    ],
  ])(
    "asks for the server's limits again after a refusal: %s",
    async (_way, route, detail, limits) => {
      const message = 'The deployment request has unknown field "scale".';
      const engine = engineWith({
        refusal: [400, { error: { code: "validation", message } }],
        detail,
        limits,
      });
      await openSettings(engine, route);
      type(maxBox(), "2");
      await userEvent.click(next());
      engine.state.limits = { maxReplicas: null };
      await userEvent.click(screen.getByTestId("deploy-submit"));
      expect(await screen.findByTestId("deploy-error")).toHaveTextContent(
        message,
      );
      await userEvent.click(screen.getByRole("button", { name: "Back" }));
      expect(await screen.findByTestId("scaling-off")).toBeInTheDocument();

      await userEvent.click(next());
      expect(screen.queryByTestId("deploy-error")).toBeNull();
      await userEvent.click(screen.getByTestId("deploy-submit"));
      await waitFor(() => expect(engine.creates).toHaveLength(2));
      expect(engine.creates[1]).not.toHaveProperty("scale");
    },
  );

  it("lets a number be cleared and typed anew", async () => {
    plan.current = "team";
    await openSettings(engineWith());
    type(maxBox(), "");
    expect(maxBox()).toHaveValue(null);
    expect(next()).toBeDisabled();
    type(maxBox(), "8");
    expect(maxBox()).toHaveValue(8);
    expect(next()).toBeEnabled();
  });
});

describe("Variables the server would refuse", () => {
  it.each([
    ["OMEGA_GATEWAY_API_KEY", /set by the deployment itself/],
    ["OMEGA_RUN_EVENTS_URL", /set by the deployment itself/],
    ["OMEGA_DEPLOY_ID", /set by the deployment itself/],
    ["NODE_OPTIONS", /changes how the container itself runs/],
    ["https_proxy", /changes how the container itself runs/],
    ["LD_PRELOAD", /changes how the container itself runs/],
  ])("stops %s in the form", (name, reason) => {
    expect(envNameProblem(name)).toMatch(reason);
  });

  it("takes names that only look alike", () => {
    for (const name of ["PATHS", "MY_PATH", "PROXY_URL", "OMEGA_STAGE"])
      expect(envNameProblem(name)).toBeNull();
  });

  it("stops variables that are too large together and names the largest", async () => {
    const engine = engineWith();
    await openSettings(engine);
    await addVariable(1, "CATALOG", "x".repeat(30 * KB));
    await addVariable(2, "PRICES", "x".repeat(31 * KB));
    expect(next()).toBeEnabled();
    await addVariable(3, "RULES", "x".repeat(29 * KB));
    await addVariable(4, "SMALL", "x");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The variables and secrets are too large together: 90.0 KB, and this server takes 79.6 KB. Largest: PRICES (31.0 KB), CATALOG (30.0 KB), RULES (29.0 KB).",
    );
    expect(next()).toBeDisabled();
  });

  it("does not offer a secret whose name the server refuses", () => {
    const [ssh, fine] = referenceableSecrets([
      { name: "SSH_PRIVATE_KEY", status: "active" },
      { name: "STORE_KEY", status: "active" },
    ]);
    expect(ssh).toMatchObject({ name: "SSH_PRIVATE_KEY", usable: false });
    expect(ssh.reason).toMatch(/changes how the container itself runs/);
    expect(fine).toMatchObject({ name: "STORE_KEY", usable: true });
    expect(secretRefsProblem(["DOCKER_TOKEN", "STORE_KEY"])).toMatch(
      /^Untick DOCKER_TOKEN to continue/,
    );
  });

  it("counts secrets, and goes by the server's own total when it says one", () => {
    expect(envSizeProblem({ A: "x".repeat(KB) }, [], 2 * KB)).toBeNull();
    for (const none of [undefined, null, 0])
      expect(envSizeProblem({ A: "x".repeat(KB) }, [], none)).toBeNull();
    expect(envSizeProblem({ A: "x".repeat(KB) }, ["B"], 2 * KB)).toMatch(
      /2\.0 KB, and this server takes 2\.0 KB/,
    );
    // Eighty values of 1 KB: no server takes them beside its own names.
    const many = Object.fromEntries(
      Array.from({ length: 80 }, (_, i) => [`SETTING_${i}`, "x".repeat(KB)]),
    );
    expect(envSizeProblem(many, [])).toMatch(/too large together/);
    expect(ENV_TOTAL_BYTES).toBeLessThan(80 * KB);
  });
});

describe("What the form says when the server refuses", () => {
  const refuse = (status, error) =>
    engineWith({ refusal: [status, { error }] });

  async function refusedWith(engine, fill = async () => {}) {
    await openSettings(engine);
    await fill();
    await deploy(engine);
    return screen.findByTestId("deploy-error");
  }

  it("shows the server's own reason", async () => {
    const message =
      "scale must contain integer min and max with 0 <= min <= max <= 2 and max >= 1.";
    const shown = await refusedWith(
      refuse(400, { code: "validation", message }),
    );
    expect(shown).toHaveTextContent(message);
    expect(shown).not.toHaveTextContent(/Try again/i);
  });

  it("says how large the variables are when the server counts more than the form", async () => {
    const shown = await refusedWith(
      refuse(400, {
        code: "env_budget_exceeded",
        message:
          "The environment needs 138799 bytes. Largest: CATALOG (30728).",
        detail: {
          budgetBytes: 128 * KB,
          headroomBytes: 32 * KB,
          totalBytes: 138799,
          largest: [
            { name: "CATALOG", bytes: 30 * KB },
            { name: "OMEGA_SERVE_TOKEN", bytes: KB },
          ],
        },
      }),
      () => addVariable(1, "CATALOG", "x".repeat(30 * KB)),
    );
    expect(shown).toHaveTextContent(
      "The variables and secrets are 7.5 KB too large together for this server. Largest: CATALOG (30.0 KB).",
    );
    expect(shown).not.toHaveTextContent(/OMEGA_|Try again/);
  });

  it("names the variables that are gone when the deployment changed meanwhile", async () => {
    const shown = await refusedWith(
      refuse(409, {
        code: "env_changed",
        message: "Revision 4 has no STORE_REGION.",
        detail: { names: ["STORE_REGION"], revision: 4 },
      }),
    );
    expect(shown).toHaveTextContent("STORE_REGION can't be kept any more");
    expect(shown).not.toHaveTextContent(/Try again/);
  });

  it("gives the code, not 'Try again', when the reason cannot be shown", async () => {
    const shown = await refusedWith(
      refuse(400, {
        code: "validation",
        message: "SOME_NAME is set by the control plane.",
      }),
    );
    expect(shown).toHaveTextContent(/refused this deployment.*\(validation\)/);
    expect(shown).not.toHaveTextContent(/Try again|SOME_NAME/);
  });

  it("explains a refused name that only some servers set themselves", async () => {
    const shown = await refusedWith(
      refuse(400, {
        code: "validation",
        message: "FI_PROJECT_NAME is set by the control plane.",
      }),
      () => addVariable(1, "FI_PROJECT_NAME", "shop"),
    );
    expect(shown).toHaveTextContent(
      "sets FI_PROJECT_NAME for that, so a deployment can't. Remove it and deploy again.",
    );
    expect(shown).not.toHaveTextContent(/Try again/);
  });

  it("still says to try again when the server failed", async () => {
    const shown = await refusedWith(refuse(500, { code: "internal" }));
    expect(shown).toHaveTextContent(/Try again/);
  });
});
