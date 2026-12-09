import { afterEach, describe, expect, it, vi } from "vitest";

import {
  DEFAULT_OMEGA_API_BASE,
  createOmegaClient,
} from "src/sections/omega/shared/omegaClient";
import { OMEGA_STATE, OmegaError } from "src/sections/omega/shared";

import {
  createHostedAgentsApi,
  hostedAgentRoutes,
  refusalAgentId,
  refusalOf,
} from "../api/hostedAgentsApi";
import {
  LOCAL_PROBLEM,
  LocalRegistryError,
  connectedServer,
  createLocalRegistry,
} from "../api/localRegistry";
import { refusal, supportTriage } from "./fixtures/agentRegistry";

const AGENT = "agt_01JDX4Q8Z6M2N5P7R9S3T4V6W8";

function json(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function hostedApi(answer) {
  const fetchImpl = vi.fn(async (url, init) => {
    const [status, body] = answer(String(url), init);
    return json(status, body);
  });
  const { omegaJson } = createOmegaClient({
    basePath: DEFAULT_OMEGA_API_BASE,
    fetchImpl,
    mintAssertion: async () => ({ token: "t" }),
  });
  return { api: createHostedAgentsApi({ omegaJson }), fetchImpl };
}

describe("hosted agents client", () => {
  it("list() GETs the workspace agents route and returns body.agents", async () => {
    const agents = [{ id: AGENT }];
    const { api, fetchImpl } = hostedApi(() => [200, { agents }]);
    await expect(api.list()).resolves.toEqual(agents);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    const [url, init] = fetchImpl.mock.calls[0];
    expect(String(url)).toBe("/omega/api/workspace/agents");
    expect(String(init?.method || "GET").toUpperCase()).toBe("GET");
  });

  it("list() puts the set filters in the query string", async () => {
    const { api, fetchImpl } = hostedApi(() => [200, { agents: [] }]);
    await api.list({ owner: "none", type: "graph", status: "live" });
    expect(String(fetchImpl.mock.calls[0][0])).toBe(
      "/omega/api/workspace/agents?owner=none&type=graph&status=live",
    );
  });

  it("list() rejects when the body has no agents array", async () => {
    const { api } = hostedApi(() => [200, { items: [] }]);
    await expect(api.list()).rejects.toBeDefined();
  });

  it("get(id) GETs the agent's route", async () => {
    const { api, fetchImpl } = hostedApi(() => [200, { id: AGENT }]);
    await expect(api.get(AGENT)).resolves.toEqual({ id: AGENT });
    expect(String(fetchImpl.mock.calls[0][0])).toBe(
      `/omega/api/workspace/agents/${AGENT}`,
    );
  });

  it("get() of something that is not an agent id rejects as not-found and never fetches", async () => {
    const { api, fetchImpl } = hostedApi(() => [200, {}]);
    await expect(api.get("not-an-id")).rejects.toMatchObject({
      state: OMEGA_STATE.NOT_FOUND,
    });
    await expect(api.get("not-an-id")).rejects.toMatchObject({
      state: "not-found",
    });
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("a 404 with the refusal envelope rejects with a not-found OmegaError", async () => {
    const { api } = hostedApi(() => [404, refusal("not_found")]);
    const error = await api.get(AGENT).catch((e) => e);
    expect(error).toBeInstanceOf(OmegaError);
    expect(error.state).toBe("not-found");
  });

  it("no request body carries actor or by", async () => {
    const { api, fetchImpl } = hostedApi(() => [200, { agents: [] }]);
    await api.list({ type: "chat" });
    for (const [, init] of fetchImpl.mock.calls) {
      const body = init?.body ? String(init.body) : "";
      expect(body).not.toMatch(/"actor"|"by"/);
    }
  });

  it("create() POSTs /workspace/agents with Idempotency-Key and accepts 201 with project '' and observeProjectId", async () => {
    const created = {
      ...supportTriage,
      id: AGENT,
      name: "new-agent",
      type: "chat",
      project: "",
      environments: supportTriage.environments.map((env) => ({
        ...env,
        deployment: null,
        source: null,
        status: "none",
        observeProjectId: null,
      })),
    };
    const { api, fetchImpl } = hostedApi(() => [201, created]);

    const res1 = await api.create(
      { name: "  new-agent  ", type: "chat", owner: "bad", actor: "bad" },
      { idempotencyKey: "k-create-1" },
    );
    expect(res1.project).toBe("");
    for (const env of res1.environments) {
      expect(env.observeProjectId).toBeNull();
    }
    const [url1, init1] = fetchImpl.mock.calls[0];
    expect(String(url1)).toBe("/omega/api/workspace/agents");
    expect(init1.method).toBe("POST");
    expect(JSON.parse(init1.body)).toEqual({ name: "new-agent", type: "chat" });
    expect(init1.headers["Idempotency-Key"]).toBe("k-create-1");

    // Re-send with the same key vs a fresh generated key on a new call.
    await api.create(
      { name: "new-agent", type: "chat" },
      { idempotencyKey: "k-create-1" },
    );
    await api.create({ name: "new-agent", type: "chat" });
    expect(fetchImpl.mock.calls[1][1].headers["Idempotency-Key"]).toBe(
      "k-create-1",
    );
    const freshKey = fetchImpl.mock.calls[2][1].headers["Idempotency-Key"];
    expect(freshKey).toMatch(/^fa-dep-agent-create-/);
    expect(freshKey).not.toBe("k-create-1");
  });

  it("setEnvironment() PUTs exactly one of observeProjectId, deployment or clear with Idempotency-Key", async () => {
    const { api, fetchImpl } = hostedApi(() => [200, supportTriage]);
    expect(hostedAgentRoutes.environment(AGENT, "dev")).toBe(
      `/workspace/agents/${AGENT}/environments/dev`,
    );

    await api.setEnvironment(
      AGENT,
      "dev",
      { observeProjectId: "proj-1" },
      { idempotencyKey: "k-env-1" },
    );
    await api.setEnvironment(
      AGENT,
      "prod",
      { deployment: "dep-0123456789abcdef" },
      { idempotencyKey: "k-env-2" },
    );
    await api.setEnvironment(AGENT, "staging", { clear: true });

    expect(fetchImpl).toHaveBeenCalledTimes(3);
    expect(JSON.parse(fetchImpl.mock.calls[0][1].body)).toEqual({
      observeProjectId: "proj-1",
    });
    expect(fetchImpl.mock.calls[0][1].headers["Idempotency-Key"]).toBe(
      "k-env-1",
    );
    expect(JSON.parse(fetchImpl.mock.calls[1][1].body)).toEqual({
      deployment: "dep-0123456789abcdef",
    });
    expect(fetchImpl.mock.calls[1][1].headers["Idempotency-Key"]).toBe(
      "k-env-2",
    );
    expect(JSON.parse(fetchImpl.mock.calls[2][1].body)).toEqual({
      clear: true,
    });
    expect(fetchImpl.mock.calls[2][1].headers["Idempotency-Key"]).toMatch(
      /^fa-dep-agent-env-/,
    );

    // Refuses invalid bodies, invalid ids/envs, or blank explicit keys before fetching.
    const before = fetchImpl.mock.calls.length;
    await expect(
      api.setEnvironment(AGENT, "dev", {
        observeProjectId: "p",
        deployment: "d",
      }),
    ).rejects.toThrow(TypeError);
    await expect(
      api.setEnvironment(AGENT, "dev", { clear: false }),
    ).rejects.toThrow(TypeError);
    await expect(
      api.setEnvironment(AGENT, "dev", { actor: "x" }),
    ).rejects.toThrow(TypeError);
    await expect(
      api.setEnvironment(AGENT, "qa", { clear: true }),
    ).rejects.toThrow(TypeError);
    await expect(
      api.setEnvironment("bad-id", "dev", { clear: true }),
    ).rejects.toThrow(TypeError);
    await expect(
      api.setEnvironment(AGENT, "dev", { clear: true }, { idempotencyKey: "" }),
    ).rejects.toThrow(TypeError);
    expect(fetchImpl).toHaveBeenCalledTimes(before);
  });

  it("list() and get() preserve observeProjectId (string|null) and empty project string", async () => {
    const emptyProject = {
      ...supportTriage,
      project: "",
      environments: supportTriage.environments.map((env) =>
        env.name === "dev"
          ? { ...env, observeProjectId: "proj-42", source: "observe" }
          : { ...env, observeProjectId: null },
      ),
    };
    const { api } = hostedApi((url) =>
      url.endsWith(AGENT)
        ? [200, emptyProject]
        : [200, { agents: [emptyProject] }],
    );
    const [listed] = await api.list();
    expect(listed.project).toBe("");
    expect(listed.environments.map((e) => e.observeProjectId)).toEqual([
      null,
      "proj-42",
      null,
      null,
    ]);
    const fetched = await api.get(AGENT);
    expect(fetched.project).toBe("");
    expect(fetched.environments[1].observeProjectId).toBe("proj-42");
  });

  it.each([
    [400, "idempotency_required", {}],
    [409, "idempotency_conflict", {}],
    [409, "environment_taken", { agentId: "agt_01JDX4R0A1B2C3D4E5F6G7H8J9" }],
    [409, "environment_derived", { deploymentId: "dep-0123456789abcdef" }],
    [403, "role_forbidden", { role: "member" }],
    [404, "not_found", {}],
  ])(
    "preserves EE %i %s refusal envelope for shared refusalOf()",
    async (status, code, detail) => {
      const { api } = hostedApi(() => [
        status,
        refusal(
          code,
          { cause: `Cause for ${code}.`, next: `Next for ${code}.`, retryable: false },
          detail,
        ),
      ]);
      const error = await api
        .setEnvironment(AGENT, "dev", { observeProjectId: "proj-1" })
        .catch((e) => e);
      expect(error).toBeInstanceOf(OmegaError);
      expect(error.status).toBe(status);
      expect(error.code).toBe(code);
      expect(refusalOf(error)).toMatchObject({
        code,
        cause: `Cause for ${code}.`,
        next: `Next for ${code}.`,
        retryable: false,
      });
      if (detail.agentId) {
        expect(refusalAgentId(error)).toBe(detail.agentId);
      }
      if (detail.deploymentId) {
        expect(error.detail?.deploymentId).toBe(detail.deploymentId);
      }
    },
  );
});

// Superseded by c5341def9c (local agents through the Studio bridge): the local
// registry no longer fetches the server's /studio/v1 routes from this page; it
// asks the embedded Studio frame (FA-AGENTS-BRIDGE-SPEC-r1). Each case below
// keeps its old intent on the bridge: no key or credentials, the right op and
// id, and each failure read as its kind. Runs are not on the bridge.
describe("local agent registry", () => {
  const server = () => "http://127.0.0.1:4191/";
  const ORIGIN = "http://127.0.0.1:4191";

  afterEach(() => {
    vi.useRealTimers();
    document.body.innerHTML = "";
  });

  // Ask through the hidden frame; `answer(request)` is what Studio says back.
  async function ask(run, answer) {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const local = createLocalRegistry({ server });
    const pending = run(local).then(
      (value) => ({ value }),
      (error) => ({ error }),
    );
    const frame = await vi.waitFor(() => {
      const found = document.querySelector(
        '[data-testid="studio-agents-frame"]',
      );
      if (!found) throw new Error("no frame yet");
      return found;
    });
    const posts = [];
    const say = (data) =>
      window.dispatchEvent(
        new MessageEvent("message", {
          data,
          origin: ORIGIN,
          source: frame.contentWindow,
        }),
      );
    vi.spyOn(frame.contentWindow, "postMessage").mockImplementation(
      (data, targetOrigin) => {
        posts.push({ data, targetOrigin });
        queueMicrotask(() => say({ id: data.id, ...answer(data) }));
      },
    );
    say({ type: "embed.hello", protocol: "omega-embed/1" });
    const outcome = await pending;
    expect(fetchSpy).not.toHaveBeenCalled();
    return { ...outcome, posts };
  }

  const refused = (code) => () => ({
    type: "embed.agents.refused",
    refusal: { code, cause: "c", next: "n", kind: "input", retryable: false },
  });

  const agent = (id, type) => ({
    id,
    name: id,
    owner: null,
    type,
    project: "p",
    environments: [],
    createdAt: null,
    updatedAt: null,
    activity: null,
  });

  it("list() asks the Studio frame for the agents, without credentials or a key, and filters here", async () => {
    const other = "agt_01JDX4S9K8M7N6P5Q4R3S2T1V0";
    const { value, posts } = await ask(
      (local) => local.list({ type: "chat" }),
      () => ({
        type: "embed.agents.result",
        op: "list",
        agents: [agent(AGENT, "chat"), agent(other, "script")],
      }),
    );
    expect(value.map((item) => item.id)).toEqual([AGENT]);
    expect(posts).toHaveLength(1);
    expect(posts[0].targetOrigin).toBe(ORIGIN);
    expect(Object.keys(posts[0].data).sort()).toEqual(["id", "op", "type"]);
    expect(posts[0].data).toMatchObject({
      type: "embed.agents.request",
      op: "list",
    });
    expect(JSON.stringify(posts[0].data)).not.toMatch(
      /authorization|token|key|credential/i,
    );
  });

  it("get(id) asks the Studio frame for that agent", async () => {
    const { value, posts } = await ask(
      (local) => local.get(AGENT),
      () => ({
        type: "embed.agents.result",
        op: "get",
        agent: agent(AGENT, "chat"),
      }),
    );
    expect(value.id).toBe(AGENT);
    expect(posts[0].data).toMatchObject({
      type: "embed.agents.request",
      op: "get",
      agentId: AGENT,
    });
  });

  it("runs(id) reads as needs-studio and never fetches: runs are read in Studio", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const local = createLocalRegistry({ server });
    const error = await local.runs(AGENT).catch((e) => e);
    expect(error).toBeInstanceOf(LocalRegistryError);
    expect(error.kind).toBe(LOCAL_PROBLEM.needsStudio);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("STUDIO_EMBED_ORIGIN_REFUSED reads as origin-refused", async () => {
    const { error } = await ask(
      (local) => local.list(),
      refused("STUDIO_EMBED_ORIGIN_REFUSED"),
    );
    expect(error).toBeInstanceOf(LocalRegistryError);
    expect(error.kind).toBe("origin-refused");
    expect(error.kind).toBe(LOCAL_PROBLEM.originRefused);
  });

  it("STUDIO_EMBED_AGENT_NOT_FOUND reads as not-found", async () => {
    const { error } = await ask(
      (local) => local.get(AGENT),
      refused("STUDIO_EMBED_AGENT_NOT_FOUND"),
    );
    expect(error).toMatchObject({ kind: "not-found" });
  });

  it("STUDIO_EMBED_REQUEST_INVALID reads as failed", async () => {
    const { error } = await ask(
      (local) => local.list(),
      refused("STUDIO_EMBED_REQUEST_INVALID"),
    );
    expect(error).toMatchObject({ kind: "failed" });
  });

  it("a result that is not an agent list reads as failed", async () => {
    const { error } = await ask(
      (local) => local.list(),
      () => ({ type: "embed.agents.result", op: "list", agents: "nope" }),
    );
    expect(error).toMatchObject({ kind: "failed" });
  });

  it("with no connected server it reads as not-connected, never fetches and mounts no frame", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const local = createLocalRegistry({ server: () => null });
    await expect(local.list()).rejects.toMatchObject({
      kind: "not-connected",
    });
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(document.querySelector("iframe")).toBeNull();
  });
});

describe("connectedServer", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    window.sessionStorage.clear();
    window.localStorage.clear();
  });

  it("returns this tab's active Studio server", () => {
    window.sessionStorage.setItem(
      "omega.studio.active",
      "http://127.0.0.1:4191",
    );
    expect(connectedServer()).toBe("http://127.0.0.1:4191");
  });

  it("falls back to the saved connections", () => {
    window.localStorage.setItem(
      "omega.studio.connections",
      JSON.stringify([{ url: "http://127.0.0.1:4200", label: "x" }]),
    );
    expect(connectedServer()).toBe("http://127.0.0.1:4200");
  });

  it("returns null with neither", () => {
    expect(connectedServer()).toBeNull();
  });

  it("never writes either storage", () => {
    const session = vi.spyOn(Storage.prototype, "setItem");
    window.sessionStorage.clear();
    window.localStorage.clear();
    connectedServer();
    expect(session).not.toHaveBeenCalled();
  });
});
