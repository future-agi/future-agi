// The local agents bridge client (FA-AGENTS-BRIDGE-SPEC-r1): FA asks the
// embedded Studio frame for its agents over omega-embed/1 messages, so the
// Omega server key never leaves the frame. Studio is mocked (fixtures/studioFrame.js).
import { afterEach, describe, expect, it, vi } from "vitest";

import { FRAME_ALLOW } from "src/sections/omega/embed";

import {
  LOCAL_PROBLEM,
  LocalRegistryError,
  createLocalRegistry,
} from "../api/localRegistry";
import { BRIDGE_TIMEOUT_MS } from "../api/studioBridge";
import { localList } from "./fixtures/agentRegistry";
import {
  STUDIO_ORIGIN,
  STUDIO_URL,
  bridgeFrames,
  hiddenStudioPeer,
  mountStudioTabFrame,
  studioPeer,
} from "./fixtures/studioFrame";

const [researchAssistant, nightlyReport] = localList.agents;
const REQUEST_ID = /^[A-Za-z0-9_-]{1,64}$/;

const registry = (options = {}) =>
  createLocalRegistry({ server: () => STUDIO_URL, ...options });

const answerList =
  (agents = localList.agents) =>
  (request, peer) =>
    peer.result(request, { op: "list", agents });

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

describe("local agents through the Studio bridge", () => {
  it("asks the Studio frame for the list after its hello and returns the agents", async () => {
    const local = registry();
    const pending = local.list();
    const { frame, peer } = await hiddenStudioPeer({ respond: answerList() });
    expect(frame.getAttribute("src")).toBe(`${STUDIO_URL}/?embed=1`);
    // Nothing is asked before Studio says hello.
    await Promise.resolve();
    expect(peer.requests).toHaveLength(0);
    peer.hello();
    await expect(pending).resolves.toEqual(localList.agents);
    expect(peer.requests).toHaveLength(1);
    const [request] = peer.requests;
    expect(Object.keys(request).sort()).toEqual(["id", "op", "type"]);
    expect(request.type).toBe("embed.agents.request");
    expect(request.op).toBe("list");
    expect(request.id).toMatch(REQUEST_ID);
  });

  it("gets one agent by id", async () => {
    const local = registry();
    const pending = local.get(nightlyReport.id);
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        studio.result(request, { op: "get", agent: nightlyReport }),
    });
    peer.hello();
    await expect(pending).resolves.toEqual(nightlyReport);
    expect(peer.requests[0]).toEqual({
      type: "embed.agents.request",
      id: peer.requests[0].id,
      op: "get",
      agentId: nightlyReport.id,
    });
  });

  it("reads environments[].source as an open string and ignores unknown fields", async () => {
    const future = {
      ...researchAssistant,
      vendorExtra: { nested: true },
      environments: researchAssistant.environments.map((env, index) =>
        index === 1
          ? {
              ...env,
              source: "edge-cluster",
              deployment: null,
              status: "live",
              region: "eu-west",
            }
          : env,
      ),
      activity: { ...researchAssistant.activity, p99: 12 },
    };
    const local = registry();
    const pending = local.list();
    const { peer } = await hiddenStudioPeer({ respond: answerList([future]) });
    peer.hello();
    const [agent] = await pending;
    expect(agent).not.toHaveProperty("vendorExtra");
    expect(agent.activity).not.toHaveProperty("p99");
    expect(agent.environments[1].source).toBe("edge-cluster");
    expect(agent.environments[1]).not.toHaveProperty("region");
    expect(agent.id).toBe(researchAssistant.id);
  });

  it("filters the list in this page by owner, type and environment status", async () => {
    const local = registry();
    const pending = local.list({ type: researchAssistant.type });
    const { peer } = await hiddenStudioPeer({ respond: answerList() });
    peer.hello();
    const agents = await pending;
    expect(agents.length).toBeGreaterThan(0);
    agents.forEach((agent) => expect(agent.type).toBe(researchAssistant.type));
    expect(Object.keys(peer.requests[0]).sort()).toEqual(["id", "op", "type"]);
  });

  it("posts with the exact Studio origin as targetOrigin, never *", async () => {
    const local = registry();
    const pending = Promise.all([local.list(), local.get(nightlyReport.id)]);
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        request.op === "list"
          ? studio.result(request, { op: "list", agents: [] })
          : studio.result(request, { op: "get", agent: nightlyReport }),
    });
    peer.hello();
    await pending;
    expect(peer.posts.length).toBeGreaterThanOrEqual(2);
    peer.posts.forEach((post) => {
      expect(post.targetOrigin).toBe(STUDIO_ORIGIN);
      expect(post.targetOrigin).not.toBe("*");
    });
  });

  it("never puts a key or token in any posted message", async () => {
    const ownPost = vi.spyOn(window, "postMessage");
    const local = registry();
    const pending = Promise.all([local.list(), local.get(nightlyReport.id)]);
    let refusedList = false;
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) => {
        if (request.op === "list" && !refusedList) {
          refusedList = true;
          studio.refuse(request, "STUDIO_EMBED_NOT_READY", { retryable: true });
        } else if (request.op === "list") {
          studio.result(request, { op: "list", agents: [] });
        } else {
          studio.result(request, { op: "get", agent: nightlyReport });
        }
      },
    });
    peer.hello();
    await pending;
    const every = [
      ...peer.posts.map((post) => post.data),
      ...ownPost.mock.calls.map(([data]) => data),
    ];
    expect(every.length).toBeGreaterThanOrEqual(3);
    every.forEach((data) => {
      expect(data.type).not.toBe("embed.key");
      const text = JSON.stringify(data);
      expect(text).not.toMatch(/token|key|secret|authorization|bearer|cookie/i);
      Object.keys(data).forEach((field) =>
        expect(["type", "id", "op", "agentId"]).toContain(field),
      );
    });
  });

  it("gives every request its own id", async () => {
    const local = registry();
    const pending = Promise.all([
      local.list(),
      local.list(),
      local.get(nightlyReport.id),
    ]);
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        request.op === "list"
          ? studio.result(request, { op: "list", agents: [] })
          : studio.result(request, { op: "get", agent: nightlyReport }),
    });
    peer.hello();
    await pending;
    const ids = peer.requests.map((request) => request.id);
    expect(ids).toHaveLength(3);
    expect(new Set(ids).size).toBe(3);
    ids.forEach((id) => expect(id).toMatch(REQUEST_ID));
  });

  describe("answers it ignores", () => {
    it("ignores an answer from another origin", async () => {
      const local = registry();
      const pending = local.list();
      const { peer } = await hiddenStudioPeer({
        respond: (request, studio) => {
          studio.say(
            {
              type: "embed.agents.result",
              id: request.id,
              op: "list",
              agents: [nightlyReport],
            },
            { from: "http://127.0.0.1:4192" },
          );
          studio.say(
            {
              type: "embed.agents.result",
              id: request.id,
              op: "list",
              agents: [nightlyReport],
            },
            { from: "https://127.0.0.1:4191" },
          );
          setTimeout(() => studio.result(request, { op: "list", agents: [] }));
        },
      });
      peer.hello();
      await expect(pending).resolves.toEqual([]);
    });

    it("ignores an answer from another window with the right origin", async () => {
      const other = mountStudioTabFrame("about:blank");
      const local = registry();
      const pending = local.list();
      const { peer } = await hiddenStudioPeer({
        respond: (request, studio) => {
          studio.say(
            {
              type: "embed.agents.result",
              id: request.id,
              op: "list",
              agents: [nightlyReport],
            },
            { source: other.contentWindow },
          );
          studio.say(
            {
              type: "embed.agents.result",
              id: request.id,
              op: "list",
              agents: [nightlyReport],
            },
            { source: window },
          );
          setTimeout(() => studio.result(request, { op: "list", agents: [] }));
        },
      });
      peer.hello();
      await expect(pending).resolves.toEqual([]);
    });

    it("ignores an answer to an id it never asked with", async () => {
      const local = registry();
      const pending = local.list();
      const { peer } = await hiddenStudioPeer({
        respond: (request, studio) => {
          studio.say({
            type: "embed.agents.result",
            id: `${request.id}x`,
            op: "list",
            agents: [nightlyReport],
          });
          studio.say({
            type: "embed.agents.refused",
            id: null,
            refusal: {
              code: "STUDIO_EMBED_ORIGIN_REFUSED",
              cause: "x",
              next: "y",
              kind: "policy",
              retryable: false,
            },
          });
          setTimeout(() => studio.result(request, { op: "list", agents: [] }));
        },
      });
      peer.hello();
      await expect(pending).resolves.toEqual([]);
    });

    it("ignores a hello from another origin and waits for Studio's", async () => {
      const local = registry();
      const pending = local.list();
      const { peer } = await hiddenStudioPeer({ respond: answerList([]) });
      peer.say(
        { type: "embed.hello", protocol: "omega-embed/1" },
        { from: "http://127.0.0.1:4192" },
      );
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(peer.requests).toHaveLength(0);
      peer.hello();
      await expect(pending).resolves.toEqual([]);
    });
  });

  it("ignores a hello from another window at Studio's origin", async () => {
    const other = mountStudioTabFrame("about:blank");
    const local = registry();
    const pending = local.list();
    const { peer } = await hiddenStudioPeer({ respond: answerList([]) });
    peer.say(
      { type: "embed.hello", protocol: "omega-embed/1" },
      { source: other.contentWindow },
    );
    peer.say(
      { type: "embed.hello", protocol: "omega-embed/1" },
      { source: window },
    );
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(peer.requests).toHaveLength(0);
    peer.hello();
    await expect(pending).resolves.toEqual([]);
  });

  describe("refusals", () => {
    const refusedWith = async (code, run = (local) => local.list()) => {
      const local = registry();
      const pending = run(local).catch((error) => error);
      const { peer } = await hiddenStudioPeer({
        respond: (request, studio) =>
          studio.refuse(request, code, { kind: "policy" }),
      });
      peer.hello();
      return pending;
    };

    it("STUDIO_EMBED_ORIGIN_REFUSED reads as origin-refused", async () => {
      const error = await refusedWith("STUDIO_EMBED_ORIGIN_REFUSED");
      expect(error).toBeInstanceOf(LocalRegistryError);
      expect(error.kind).toBe(LOCAL_PROBLEM.originRefused);
    });

    it("STUDIO_EMBED_AGENTS_UNAVAILABLE reads as unavailable", async () => {
      const error = await refusedWith("STUDIO_EMBED_AGENTS_UNAVAILABLE");
      expect(error.kind).toBe(LOCAL_PROBLEM.unavailable);
    });

    it("STUDIO_EMBED_AGENT_NOT_FOUND on get reads as not-found", async () => {
      const error = await refusedWith("STUDIO_EMBED_AGENT_NOT_FOUND", (local) =>
        local.get(nightlyReport.id),
      );
      expect(error.kind).toBe(LOCAL_PROBLEM.notFound);
    });

    it("STUDIO_EMBED_REQUEST_INVALID and unknown codes read as failed", async () => {
      expect((await refusedWith("STUDIO_EMBED_REQUEST_INVALID")).kind).toBe(
        LOCAL_PROBLEM.failed,
      );
      document.body.innerHTML = "";
      expect((await refusedWith("STUDIO_EMBED_SOMETHING_NEW")).kind).toBe(
        LOCAL_PROBLEM.failed,
      );
    });

    it("rejects an embed.agents.refused without a code for the pending request id as failed", async () => {
      // Only the code decides what a refusal means; a refusal without one is
      // unreadable. A refusal missing only optional fields stays readable
      // (embed/__tests__/agents-protocol.test.js).
      const local = registry();
      const pending = local.list().catch((error) => error);
      const { peer } = await hiddenStudioPeer({
        respond: (request, studio) =>
          studio.say({
            type: "embed.agents.refused",
            id: request.id,
            refusal: { kind: "setup", retryable: true },
          }),
      });
      peer.hello();
      const error = await pending;
      expect(error).toBeInstanceOf(LocalRegistryError);
      expect(error.kind).toBe(LOCAL_PROBLEM.failed);
    });

    it("drops unknown envelope fields on embed.agents.result via parseChildMessage", async () => {
      const local = registry();
      const pending = local.list();
      const { peer } = await hiddenStudioPeer({
        respond: (request, studio) =>
          studio.say({
            type: "embed.agents.result",
            id: request.id,
            op: "list",
            agents: [nightlyReport],
            unexpected: "drop-me",
          }),
      });
      peer.hello();
      await expect(pending).resolves.toEqual([nightlyReport]);
    });

    it("retries STUDIO_EMBED_NOT_READY with a new id and returns the later answer", async () => {
      const local = registry();
      const pending = local.list();
      const { peer } = await hiddenStudioPeer({
        respond: (request, studio) =>
          studio.requests.length < 3
            ? studio.refuse(request, "STUDIO_EMBED_NOT_READY", {
                retryable: true,
              })
            : studio.result(request, { op: "list", agents: [nightlyReport] }),
      });
      peer.hello();
      await expect(pending).resolves.toEqual([nightlyReport]);
      expect(peer.requests).toHaveLength(3);
      expect(new Set(peer.requests.map((r) => r.id)).size).toBe(3);
    });

    it("reads as not-ready when Studio is still not ready at the timeout", async () => {
      vi.useFakeTimers();
      const local = registry();
      const pending = local.list().catch((error) => error);
      const { peer } = await hiddenStudioPeer({
        respond: (request, studio) =>
          studio.refuse(request, "STUDIO_EMBED_NOT_READY", { retryable: true }),
      });
      peer.hello();
      await vi.advanceTimersByTimeAsync(BRIDGE_TIMEOUT_MS + 1000);
      const error = await pending;
      expect(error.kind).toBe(LOCAL_PROBLEM.notReady);
      const asked = peer.requests.length;
      expect(asked).toBeGreaterThan(1);
      // Backoff: far fewer requests than one per 100 ms.
      expect(asked).toBeLessThan(BRIDGE_TIMEOUT_MS / 500);
    });
  });

  describe("timeouts", () => {
    it("waits 12 s for Studio", () => {
      expect(BRIDGE_TIMEOUT_MS).toBe(12_000);
    });

    it("reads as an Omega that cannot share its agents when Studio is there and never answers", async () => {
      vi.useFakeTimers();
      const local = registry();
      const pending = local.list().catch((error) => error);
      const { peer } = await hiddenStudioPeer();
      peer.hello();
      await vi.advanceTimersByTimeAsync(BRIDGE_TIMEOUT_MS - 100);
      expect(await Promise.race([pending, "pending"])).toBe("pending");
      await vi.advanceTimersByTimeAsync(200);
      const error = await pending;
      expect(error).toBeInstanceOf(LocalRegistryError);
      expect(error.kind).toBe(LOCAL_PROBLEM.notShared);
    });

    it("reads as unavailable when Studio came late and there was little time to answer", async () => {
      vi.useFakeTimers();
      const local = registry();
      const pending = local.list().catch((error) => error);
      const { peer } = await hiddenStudioPeer();
      await vi.advanceTimersByTimeAsync(BRIDGE_TIMEOUT_MS - 2_000);
      peer.hello();
      await vi.advanceTimersByTimeAsync(2_100);
      expect((await pending).kind).toBe(LOCAL_PROBLEM.unavailable);
    });

    it("reads as unavailable when the frame never says hello", async () => {
      vi.useFakeTimers();
      const local = registry();
      const pending = local.list().catch((error) => error);
      const { peer } = await hiddenStudioPeer({ respond: answerList() });
      await vi.advanceTimersByTimeAsync(BRIDGE_TIMEOUT_MS + 100);
      expect((await pending).kind).toBe(LOCAL_PROBLEM.unavailable);
      expect(peer.requests).toHaveLength(0);
    });
  });

  describe("agent ids", () => {
    it.each([
      "agt_unknown",
      "agt_01JDX4Q8Z6M2N5P7R9S3T4V6WU",
      "agt_01jdx4q8z6m2n5p7r9s3t4v6w8",
      `${nightlyReport.id}0`,
      "../agents",
      "",
    ])("never sends get for %j", async (bad) => {
      const local = registry();
      const error = await local.get(bad).catch((e) => e);
      expect(error).toBeInstanceOf(LocalRegistryError);
      expect(error.kind).toBe(LOCAL_PROBLEM.notFound);
      expect(bridgeFrames()).toHaveLength(0);
    });
  });

  describe("the frame", () => {
    it("mounts one hidden frame however many hold it, and removes it when the last lets go", async () => {
      const local = registry();
      const releaseA = local.attach();
      const releaseB = local.attach();
      const pending = Promise.all([local.list(), local.list()]);
      const { frame, peer } = await hiddenStudioPeer({
        respond: answerList([]),
      });
      peer.hello();
      await pending;
      expect(bridgeFrames()).toHaveLength(1);
      expect(frame.hasAttribute("sandbox")).toBe(false);
      expect(frame.getAttribute("allow")).toBe(FRAME_ALLOW);
      expect(frame.getAttribute("referrerpolicy")).toBe("no-referrer");
      expect(frame.getAttribute("aria-hidden")).toBe("true");
      expect(frame.getAttribute("tabindex")).toBe("-1");
      expect(frame.style.width).toBe("0px");
      expect(frame.style.height).toBe("0px");
      releaseA();
      expect(bridgeFrames()).toHaveLength(1);
      releaseB();
      expect(bridgeFrames()).toHaveLength(0);
    });

    it("keeps the frame it said hello from for the next request", async () => {
      const local = registry();
      const release = local.attach();
      const first = local.list();
      const { peer } = await hiddenStudioPeer({ respond: answerList([]) });
      peer.hello();
      await first;
      await expect(local.list()).resolves.toEqual([]);
      expect(peer.requests).toHaveLength(2);
      expect(bridgeFrames()).toHaveLength(1);
      release();
      expect(bridgeFrames()).toHaveLength(0);
    });

    it("uses the Studio tab's frame when one is mounted, without a hidden frame", async () => {
      const tab = mountStudioTabFrame();
      const peer = studioPeer(tab, { respond: answerList([nightlyReport]) });
      const local = registry();
      const release = local.attach();
      await expect(local.list()).resolves.toEqual([nightlyReport]);
      expect(bridgeFrames()).toHaveLength(0);
      expect(peer.requests).toHaveLength(1);
      expect(peer.posts[0].targetOrigin).toBe(STUDIO_ORIGIN);
      release();
      expect(tab.isConnected).toBe(true);
    });

    it("ignores a Studio frame of another server", async () => {
      const other = studioPeer(
        mountStudioTabFrame("http://127.0.0.1:5000/?embed=1"),
        {
          origin: "http://127.0.0.1:5000",
          respond: answerList([nightlyReport]),
        },
      );
      const local = registry();
      const pending = local.list();
      const { peer } = await hiddenStudioPeer({ respond: answerList([]) });
      expect(bridgeFrames()).toHaveLength(1);
      peer.hello();
      await expect(pending).resolves.toEqual([]);
      expect(other.posts).toHaveLength(0);
      expect(peer.requests).toHaveLength(1);
    });

    it("with no saved connection mounts nothing and reads as not-connected", async () => {
      const local = createLocalRegistry({ server: () => null });
      const release = local.attach();
      const error = await local.list().catch((e) => e);
      expect(error.kind).toBe(LOCAL_PROBLEM.notConnected);
      expect(bridgeFrames()).toHaveLength(0);
      release();
    });
  });

  it("never fetches the local server from this page", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const local = registry();
    const pending = Promise.all([
      local.list(),
      local.runs(nightlyReport.id).catch((error) => error),
    ]);
    const { peer } = await hiddenStudioPeer({ respond: answerList([]) });
    peer.hello();
    const [, runsError] = await pending;
    expect(runsError.kind).toBe(LOCAL_PROBLEM.needsStudio);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("stops at once, asking nothing, when the read is already cancelled", async () => {
    const controller = new AbortController();
    controller.abort();
    const tab = mountStudioTabFrame();
    const peer = studioPeer(tab, { respond: answerList([]) });
    const local = registry();
    const started = Date.now();
    const error = await local
      .list(undefined, { signal: controller.signal })
      .catch((e) => e);
    expect(error.name).toBe("AbortError");
    expect(Date.now() - started).toBeLessThan(1000);
    expect(peer.posts).toHaveLength(0);
  });
});
