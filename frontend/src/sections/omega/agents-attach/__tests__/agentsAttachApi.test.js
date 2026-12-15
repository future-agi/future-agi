import { describe, expect, it } from "vitest";

import { OmegaError } from "src/sections/omega/shared";

import {
  agentsAttachRoutes,
  createAgentsAttachApi,
  createAgentsAttachClient,
  refusalAgentId,
  refusalApprovalId,
  refusalDeploymentId,
  refusalOf,
} from "../agentsAttachApi";
import {
  IDEMPOTENCY_CONFLICT_COPY,
  ROLE_FORBIDDEN_COPY,
  attachErrorCopy,
} from "../attachErrors";
import {
  AGENT_RECORD_ROOT,
  DEFAULT_ENVIRONMENT,
  DEPLOYMENT_RECORD_ROOT,
  ENVIRONMENTS,
  agentRecordPath,
  deploymentRecordPath,
  findAttachment,
  occupantOf,
} from "../attachModel";
import {
  BILLING_FLOW,
  SUPPORT_BOT,
  TRIAGE,
  agentItem,
  createAgentsMock,
  eeRefusal,
  sampleAgents,
} from "./fixtures/agentsMock";

const PROJECT = "project-1";

function client(mock = createAgentsMock()) {
  return {
    mock,
    api: createAgentsAttachClient({
      fetchImpl: mock.fetch,
      mintAssertion: async () => ({ token: "t" }),
    }),
  };
}

const putBodies = (mock) =>
  mock.requests.filter((r) => r.method === "PUT").map((r) => r.body);

describe("agents attach routes", () => {
  it("names the hosted workspace routes", () => {
    expect(agentsAttachRoutes.list()).toBe("/workspace/agents");
    expect(agentsAttachRoutes.create()).toBe("/workspace/agents");
    expect(agentsAttachRoutes.environment(SUPPORT_BOT, "dev")).toBe(
      `/workspace/agents/${SUPPORT_BOT}/environments/dev`,
    );
  });

  it("encodes the agent id and refuses an environment outside the four", () => {
    expect(agentsAttachRoutes.environment("a/b", "prod")).toBe(
      "/workspace/agents/a%2Fb/environments/prod",
    );
    expect(() => agentsAttachRoutes.environment(SUPPORT_BOT, "qa")).toThrow(
      TypeError,
    );
  });
});

describe("agents attach client over the shared Omega client", () => {
  it("reads the agents list through GET /omega/api/workspace/agents", async () => {
    const { api, mock } = client();
    const agents = await api.list();
    expect(agents.map((a) => a.name)).toEqual([
      "Support bot",
      "Invoice flow",
      "Ticket triage",
    ]);
    expect(mock.requests).toEqual([
      { method: "GET", path: "/workspace/agents" },
    ]);
  });

  it("creates an agent with exactly a trimmed name and a type", async () => {
    const { api, mock } = client();
    const agent = await api.create({ name: "  Checkout agent ", type: "chat" });
    expect(agent).toMatchObject({ name: "Checkout agent", type: "chat" });
    expect(agent.id).toMatch(/^agt_[0-9A-Z]{26}$/);
    expect(mock.requests).toEqual([
      {
        method: "POST",
        path: "/workspace/agents",
        body: { name: "Checkout agent", type: "chat" },
      },
    ]);
  });

  it("attaches with a body of only observeProjectId and answers the agent", async () => {
    const { api, mock } = client();
    const agent = await api.attach(TRIAGE, "dev", PROJECT);
    expect(agent.environments[1]).toMatchObject({
      name: "dev",
      observeProjectId: PROJECT,
      source: "observe",
      deployment: null,
    });
    expect(mock.requests).toEqual([
      {
        method: "PUT",
        path: `/workspace/agents/${TRIAGE}/environments/dev`,
        body: { observeProjectId: PROJECT },
      },
    ]);
  });

  it("clears with a body of only clear: true", async () => {
    const { api, mock } = client();
    const agent = await api.clear(BILLING_FLOW, "dev");
    expect(agent.environments[1]).toMatchObject({
      observeProjectId: null,
      deployment: null,
      source: null,
    });
    expect(putBodies(mock)).toEqual([{ clear: true }]);
  });

  it("never sends an owner or actor key, whatever the caller passes", async () => {
    const { api, mock } = client();
    await api.create({
      name: "Extra keys agent",
      type: "other",
      owner: { kind: "user", display: "mallory@example.com" },
      actor: "mallory",
    });
    await api.attach(TRIAGE, "prod", PROJECT, { actor: "mallory" });
    await api.clear(TRIAGE, "prod", { owner: "mallory" });
    for (const request of mock.requests) {
      expect(Object.keys(request.body)).not.toContain("owner");
      expect(Object.keys(request.body)).not.toContain("actor");
    }
    for (const body of putBodies(mock)) {
      const keys = Object.keys(body);
      expect(keys).toHaveLength(1);
      expect(["observeProjectId", "deployment", "clear"]).toContain(keys[0]);
    }
  });

  it("refuses to send an empty project id", async () => {
    const { api, mock } = client();
    await expect(api.attach(TRIAGE, "dev", "")).rejects.toThrow(TypeError);
    expect(mock.requests).toEqual([]);
  });

  it("keeps the refusal envelope's cause and next on the thrown error", async () => {
    const { api } = client();
    const error = await api
      .create({ name: "support BOT", type: "chat" })
      .catch((e) => e);
    expect(error).toBeInstanceOf(OmegaError);
    expect(error.status).toBe(409);
    expect(error.code).toBe("name_taken");
    expect(refusalOf(error)).toEqual({
      kind: "conflict",
      code: "name_taken",
      cause: 'An agent named "support BOT" is already in this workspace.',
      next: "Choose another name, or add the project to that agent.",
      retryable: false,
    });
  });

  it("reads environment_taken naming the other agent in next", async () => {
    const { api } = client();
    const error = await api
      .attach(SUPPORT_BOT, "dev", "project-other")
      .catch((e) => e);
    expect(error.status).toBe(409);
    expect(refusalOf(error)).toMatchObject({
      code: "environment_taken",
      cause: "This Observe project is already in another agent.",
      next: "Remove it from Invoice flow (dev) first, then add it here.",
    });
  });

  it("surfaces the other agent's id from an EE environment_taken body", async () => {
    const mock = createAgentsMock();
    mock.respond = () => [
      409,
      {
        schemaVersion: 1,
        error: {
          code: "environment_taken",
          message: "taken",
          detail: {
            refusal: {
              kind: "conflict",
              code: "environment_taken",
              cause: "This Observe project is already in another agent.",
              next: "Remove it from the other agent first.",
              retryable: false,
            },
            agentId: BILLING_FLOW,
          },
        },
      },
    ];
    const { api } = client(mock);
    const error = await api.attach(TRIAGE, "dev", PROJECT).catch((e) => e);
    expect(error.code).toBe("environment_taken");
    expect(refusalOf(error)).toMatchObject({ code: "environment_taken" });
    expect(refusalAgentId(error)).toBe(BILLING_FLOW);
  });

  it("surfaces a Core refusal under plural details with its approval id", async () => {
    const mock = createAgentsMock();
    mock.respond = () => [
      403,
      {
        error: {
          code: "approval_required",
          details: {
            refusal: {
              kind: "approval",
              code: "approval_required",
              cause: "An owner has to approve this change.",
              next: "Ask a workspace owner to approve it.",
              retryable: true,
            },
            approvalId: "approval-7",
          },
        },
      },
    ];
    const { api } = client(mock);
    const error = await api.attach(TRIAGE, "dev", PROJECT).catch((e) => e);
    expect(error.code).toBe("approval_required");
    expect(refusalOf(error)).toMatchObject({
      code: "approval_required",
      retryable: true,
      next: "Ask a workspace owner to approve it.",
    });
    expect(refusalApprovalId(error)).toBe("approval-7");
  });

  it("still reads the legacy top-level refusal and takes its code", async () => {
    const mock = createAgentsMock();
    mock.respond = () => [
      409,
      {
        error: {
          refusal: {
            kind: "conflict",
            code: "environment_taken",
            cause: "This Observe project is already in another agent.",
            next: "Remove it first.",
            retryable: false,
          },
        },
      },
    ];
    const { api } = client(mock);
    const error = await api.attach(TRIAGE, "dev", PROJECT).catch((e) => e);
    expect(error.code).toBe("environment_taken");
    expect(refusalOf(error)).toMatchObject({ next: "Remove it first." });
    expect(refusalAgentId(error)).toBeNull();
  });

  it("has no refusal for an error without the envelope", () => {
    expect(refusalOf(new Error("x"))).toBeNull();
    expect(refusalOf(null)).toBeNull();
    expect(
      refusalOf(new OmegaError({ state: "error", status: 500 })),
    ).toBeNull();
  });

  it("drops a refusal whose words a customer must not read", async () => {
    const mock = createAgentsMock();
    mock.respond = () => [
      409,
      {
        error: {
          refusal: {
            kind: "conflict",
            code: "environment_taken",
            cause: "upstream 10.0.0.12 refused",
            next: "ask the operator",
            retryable: false,
          },
        },
      },
    ];
    const { api } = client(mock);
    const error = await api.attach(TRIAGE, "dev", PROJECT).catch((e) => e);
    expect(error.code).toBe("environment_taken");
    expect(refusalOf(error)).toMatchObject({ cause: null, next: null });
  });

  it("treats a list answer without an agents array as a failure", async () => {
    const mock = createAgentsMock();
    mock.respond = (method) =>
      method === "GET" ? [200, { rows: [] }] : undefined;
    const { api } = client(mock);
    await expect(api.list()).rejects.toBeInstanceOf(OmegaError);
  });

  it("works with an injected omegaJson", async () => {
    const calls = [];
    const api = createAgentsAttachApi({
      omegaJson: async (path, init) => {
        calls.push({ path, init });
        return { agents: [] };
      },
    });
    await api.list();
    expect(calls).toEqual([{ path: "/workspace/agents", init: undefined }]);
  });
});

describe("attach model", () => {
  it("lists the four environments in order and defaults to dev", () => {
    expect(ENVIRONMENTS.map((e) => e.name)).toEqual([
      "local",
      "dev",
      "staging",
      "prod",
    ]);
    expect(DEFAULT_ENVIRONMENT).toBe("dev");
  });

  it("finds which agent and environment hold a project", () => {
    const agents = sampleAgents();
    expect(findAttachment(agents, PROJECT)).toBeNull();
    expect(findAttachment(agents, "project-other")).toEqual({
      agent: agents[1],
      environment: agents[1].environments[1],
    });
    expect(findAttachment(undefined, PROJECT)).toBeNull();
  });

  it("says what an environment holds", () => {
    const [support, invoice, triage] = sampleAgents();
    expect(occupantOf(support.environments[3])).toEqual({
      kind: "deployment",
      value: "dep-0123456789abcdef",
    });
    expect(occupantOf(invoice.environments[1])).toEqual({
      kind: "observe",
      value: "project-other",
    });
    expect(occupantOf(triage.environments[0])).toBeNull();
  });

  it("links an agent to its hosted registry record", () => {
    expect(AGENT_RECORD_ROOT).toBe("/dashboard/deployments/agents/hosted");
    expect(agentRecordPath(SUPPORT_BOT)).toBe(
      `/dashboard/deployments/agents/hosted/${SUPPORT_BOT}`,
    );
  });

  it("links only real deployment ids (dep- + 16 hex chars) and rejects other route names", () => {
    expect(DEPLOYMENT_RECORD_ROOT).toBe("/dashboard/deployments");
    expect(deploymentRecordPath("dep-0123456789abcdef")).toBe(
      "/dashboard/deployments/dep-0123456789abcdef",
    );
    for (const bad of ["new", "secrets", "agents", "dep-short", "../bad", "", null]) {
      expect(deploymentRecordPath(bad), String(bad)).toBeNull();
    }
  });
});

describe("EE c122eeagw write contract, idempotency, refusals and read shapes", () => {
  it("sends a fresh Idempotency-Key header on every write, keeps an explicit key on retry, and rejects a blank key", async () => {
    const { api, mock } = client();
    await api.create({ name: "Keyed agent", type: "chat" });
    await api.attach(TRIAGE, "dev", PROJECT);
    await api.attachDeployment(TRIAGE, "staging", "dep-abcdef0123456789");
    await api.clear(TRIAGE, "dev");

    const generated = mock.calls.map((c) => c.idempotencyKey);
    expect(generated).toHaveLength(4);
    for (const key of generated) {
      expect(key).toMatch(/^fa-dep-agent-/);
    }
    expect(new Set(generated).size).toBe(4);
    expect(mock.calls[2].body).toEqual({ deployment: "dep-abcdef0123456789" });

    // Re-sending with an explicit key transmits the exact same header; a fresh call gets a new key.
    await api.create(
      { name: "Stable agent", type: "workflow" },
      { idempotencyKey: "k-stable-1" },
    );
    await api.create(
      { name: "Stable agent", type: "workflow" },
      { idempotencyKey: "k-stable-1" },
    );
    await api.create({ name: "Another agent", type: "workflow" });
    expect(mock.calls.at(-3).idempotencyKey).toBe("k-stable-1");
    expect(mock.calls.at(-2).idempotencyKey).toBe("k-stable-1");
    expect(mock.calls.at(-1).idempotencyKey).toMatch(/^fa-dep-agent-create-/);
    expect(mock.calls.at(-1).idempotencyKey).not.toBe("k-stable-1");

    const before = mock.calls.length;
    await expect(
      api.create({ name: "Bad key", type: "chat" }, { idempotencyKey: "" }),
    ).rejects.toThrow(TypeError);
    await expect(
      api.attach(TRIAGE, "dev", PROJECT, { idempotencyKey: "   " }),
    ).rejects.toThrow(TypeError);
    await expect(
      api.attachDeployment(TRIAGE, "dev", "", { idempotencyKey: "k-ok" }),
    ).rejects.toThrow(TypeError);
    expect(mock.calls).toHaveLength(before);
  });

  it("reads 400 idempotency_required through the shared refusal reader", async () => {
    const mock = createAgentsMock({ requireIdempotencyKey: true });
    mock.respond = () =>
      eeRefusal(
        400,
        "idempotency_required",
        "An Idempotency-Key header is required.",
        "Send the request again with an Idempotency-Key.",
        "invalid",
      );
    const { api } = client(mock);
    const error = await api.attach(TRIAGE, "dev", PROJECT).catch((e) => e);
    expect(error.status).toBe(400);
    expect(error.code).toBe("idempotency_required");
    expect(refusalOf(error)).toMatchObject({
      code: "idempotency_required",
      cause: "An Idempotency-Key header is required.",
      next: "Send the request again with an Idempotency-Key.",
    });
    expect(attachErrorCopy(error)).toMatchObject({
      code: "idempotency_required",
      cause: "An Idempotency-Key header is required.",
      next: "Send the request again with an Idempotency-Key.",
      retryMode: "fresh",
    });
  });

  it("maps 409 idempotency_conflict to conflict copy with a fresh-key retry mode", async () => {
    const mock = createAgentsMock();
    mock.respond = () =>
      eeRefusal(
        409,
        "idempotency_conflict",
        "Idempotency-Key was already used for another change.",
        "Start a fresh request.",
        "conflict",
      );
    const { api } = client(mock);
    const error = await api
      .attach(TRIAGE, "prod", PROJECT, { idempotencyKey: "k-conflict" })
      .catch((e) => e);
    expect(error.status).toBe(409);
    expect(error.code).toBe("idempotency_conflict");
    expect(refusalOf(error)).toMatchObject({ code: "idempotency_conflict" });
    expect(attachErrorCopy(error)).toMatchObject({
      code: "idempotency_conflict",
      cause: IDEMPOTENCY_CONFLICT_COPY,
      retryMode: "fresh",
    });
  });

  it("reads 409 environment_taken with holder agent id and record link even if the agent is not cached", async () => {
    const unseenId = "agt_01JDUNSEEN000000000000000Z";
    const mock = createAgentsMock();
    mock.respond = () =>
      eeRefusal(
        409,
        "environment_taken",
        "This Observe project is already in another agent.",
        "Remove it from that agent first.",
        "conflict",
        { agentId: unseenId },
      );
    const { api } = client(mock);
    const error = await api.attach(TRIAGE, "dev", PROJECT).catch((e) => e);
    expect(error.status).toBe(409);
    expect(refusalAgentId(error)).toBe(unseenId);
    expect(
      attachErrorCopy(error, {
        agents: sampleAgents(),
        projectId: PROJECT,
        targetAgentId: TRIAGE,
      }),
    ).toMatchObject({
      code: "environment_taken",
      link: {
        to: `/dashboard/deployments/agents/hosted/${unseenId}`,
        label: `Open ${unseenId}`,
      },
      retryMode: "none",
    });
  });

  it("reads 409 environment_derived with deploymentId (or text fallback), links real dep ids, and omits links for non-dep ids", async () => {
    const depId = "dep-0123456789abcdef";
    const mock = createAgentsMock();
    mock.respond = () =>
      eeRefusal(
        409,
        "environment_derived",
        "This environment comes from a project deployment's environment label.",
        "Open the deployment and change its environment label there.",
        "conflict",
        { deploymentId: depId },
      );
    const { api } = client(mock);
    const error = await api.attach(SUPPORT_BOT, "prod", PROJECT).catch((e) => e);
    expect(error.status).toBe(409);
    expect(error.code).toBe("environment_derived");
    expect(refusalOf(error)).toMatchObject({
      code: "environment_derived",
      cause:
        "This environment comes from a project deployment's environment label.",
      next: "Open the deployment and change its environment label there.",
    });
    expect(refusalDeploymentId(error)).toBe(depId);
    expect(attachErrorCopy(error)).toMatchObject({
      code: "environment_derived",
      link: {
        to: `/dashboard/deployments/${depId}`,
        label: `Open deployment ${depId}`,
      },
      retryMode: "none",
    });

    // Also reads deploymentId from refusal text when detail carries no separate id.
    const fromText = {
      status: 409,
      code: "environment_derived",
      detail: {
        refusal: {
          kind: "conflict",
          code: "environment_derived",
          cause: `Environment prod comes from deployment ${depId}.`,
          next: "Change its environment label on that deployment.",
          retryable: false,
        },
      },
    };
    expect(refusalDeploymentId(fromText)).toBe(depId);

    // Non-deployment ids (like route segments "new", "secrets", "agents") produce no link.
    for (const nonDep of ["new", "secrets", "agents", "greeter"]) {
      const copy = attachErrorCopy({
        status: 409,
        code: "environment_derived",
        detail: {
          deploymentId: nonDep,
          refusal: {
            kind: "conflict",
            code: "environment_derived",
            cause: "Derived from deployment.",
            next: "Change the deployment's environment label.",
            retryable: false,
          },
        },
      });
      expect(copy.link, nonDep).toBeNull();
    }
  });

  it("maps 403 role_forbidden to owner/admin copy with no retry", async () => {
    const mock = createAgentsMock();
    mock.respond = () =>
      eeRefusal(
        403,
        "role_forbidden",
        "Your workspace role cannot change agents.",
        "Ask a workspace owner or admin to make this change.",
        "permission",
        { role: "member" },
      );
    const { api } = client(mock);
    const error = await api.attach(TRIAGE, "dev", PROJECT).catch((e) => e);
    expect(error.status).toBe(403);
    expect(error.code).toBe("role_forbidden");
    expect(attachErrorCopy(error)).toMatchObject({
      code: "role_forbidden",
      cause: ROLE_FORBIDDEN_COPY,
      next: "Ask a workspace owner or admin to make this change.",
      retryMode: "none",
    });
  });

  it("reads 404 not_found through the shared refusal reader", async () => {
    const { api } = client();
    const error = await api
      .attach("agt_01JDMISSING000000000000000", "dev", PROJECT)
      .catch((e) => e);
    expect(error.status).toBe(404);
    expect(error.code).toBe("not_found");
    expect(refusalOf(error)).toMatchObject({
      code: "not_found",
      cause: "That agent is not in this workspace.",
      next: "Reload the agents list and choose again.",
    });
    expect(attachErrorCopy(error)).toMatchObject({
      code: "not_found",
      retryMode: "none",
    });
  });

  it("accepts POST 201 with project '' and GET list where every environment carries observeProjectId (string|null)", async () => {
    const createdItem = agentItem({
      id: "agt_01JDPOST201000000000000000",
      name: "Empty project agent",
      type: "script",
      project: "",
    });
    const listItems = [
      createdItem,
      agentItem({
        id: BILLING_FLOW,
        name: "Invoice flow",
        project: "",
        envs: {
          dev: {
            observeProjectId: PROJECT,
            source: "observe",
            status: "live",
          },
        },
      }),
    ];
    const mock = createAgentsMock();
    mock.respond = (method) => {
      if (method === "POST") return [201, createdItem];
      if (method === "GET") return [200, { agents: listItems }];
      return undefined;
    };
    const { api } = client(mock);

    const created = await api.create({
      name: "Empty project agent",
      type: "script",
    });
    expect(created).toEqual(createdItem);
    expect(created.project).toBe("");
    expect(created.environments.map((e) => e.observeProjectId)).toEqual([
      null,
      null,
      null,
      null,
    ]);

    const agents = await api.list();
    expect(agents).toEqual(listItems);
    expect(agents[1].environments.map((e) => e.observeProjectId)).toEqual([
      null,
      PROJECT,
      null,
      null,
    ]);
  });
});
