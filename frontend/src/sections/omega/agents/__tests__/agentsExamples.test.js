// Examples of each omega-embed/1 agents message (FA-AGENTS-BRIDGE-SPEC-r1),
// matching Studio's canonical packages/studio-protocol/openapi/omega-embed-1.json
// (embed/omega-embed-1.json, pinned by canonical-contract.test.js).
import { afterEach, describe, expect, it, vi } from "vitest";

import canonicalFixture from "src/sections/omega/embed/omega-embed-1.json";

import examples from "../api/omega-embed-1.agents-examples.json";
import { LOCAL_PROBLEM, createLocalRegistry } from "../api/localRegistry";
import { AGENTS_MESSAGE, AGENTS_REFUSAL } from "../api/studioBridge";
import { STUDIO_URL, hiddenStudioPeer } from "./fixtures/studioFrame";

const [listResultExample, getResultExample, refusedExample] =
  examples.childToParent;
const [listRequestExample, getRequestExample] = examples.parentToChild;

const expectedAgent = {
  ...getResultExample.agent,
  environments: getResultExample.agent.environments.map((env) => ({
    ...env,
    observeProjectId: null,
  })),
};

afterEach(() => {
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

describe("omega-embed/1 agents message examples", () => {
  it("has examples of each agents message, matching the canonical fixture on omega-embed/1", () => {
    expect(examples.protocol).toBe("omega-embed/1");
    expect(
      [...examples.childToParent, ...examples.parentToChild].map(
        ({ type }) => type,
      ),
    ).toEqual([
      AGENTS_MESSAGE.result,
      AGENTS_MESSAGE.result,
      AGENTS_MESSAGE.refused,
      AGENTS_MESSAGE.request,
      AGENTS_MESSAGE.request,
    ]);
    expect(examples.childToParent).toEqual(
      canonicalFixture.childToParent.filter(({ type }) =>
        type.startsWith("embed.agents."),
      ),
    );
    expect(examples.parentToChild).toEqual(
      canonicalFixture.parentToChild.filter(({ type }) =>
        type.startsWith("embed.agents."),
      ),
    );
    expect(Object.values(AGENTS_REFUSAL)).toContain(
      refusedExample.refusal.code,
    );
    expect(refusedExample.refusal).toMatchObject({
      code: AGENTS_REFUSAL.notReady,
      kind: "setup",
      retryable: true,
      docs: "docs/public-docs/reference/cli/dev.md#agents-bridge",
    });
  });

  it("the list request FA posts has exactly the example's shape", async () => {
    const local = createLocalRegistry({ server: () => STUDIO_URL });
    const pending = local.list();
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        studio.say({ ...listResultExample, id: request.id }),
    });
    peer.hello();
    await expect(pending).resolves.toEqual([expectedAgent]);
    const [request] = peer.requests;
    expect(Object.keys(request).sort()).toEqual(
      Object.keys(listRequestExample).sort(),
    );
    expect({ ...request, id: listRequestExample.id }).toEqual(
      listRequestExample,
    );
  });

  it("the get request FA posts has exactly the example's shape", async () => {
    const local = createLocalRegistry({ server: () => STUDIO_URL });
    const pending = local.get(getRequestExample.agentId);
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        studio.say({ ...getResultExample, id: request.id }),
    });
    peer.hello();
    await expect(pending).resolves.toEqual(expectedAgent);
    const [request] = peer.requests;
    expect(Object.keys(request).sort()).toEqual(
      Object.keys(getRequestExample).sort(),
    );
    expect({ ...request, id: getRequestExample.id }).toEqual(getRequestExample);
  });

  it("the refused example reads as Studio still connecting once the wait ends", async () => {
    vi.useFakeTimers();
    const local = createLocalRegistry({ server: () => STUDIO_URL });
    const pending = local.list().catch((error) => error);
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        studio.say({ ...refusedExample, id: request.id }),
    });
    peer.hello();
    await vi.advanceTimersByTimeAsync(13_000);
    expect((await pending).kind).toBe(LOCAL_PROBLEM.notReady);
    vi.useRealTimers();
  });
});
