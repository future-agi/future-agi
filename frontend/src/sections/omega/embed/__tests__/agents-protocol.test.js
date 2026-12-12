import { describe, expect, it } from "vitest";

import fixture from "../omega-embed-1.json";
import { parseChildMessage } from "../protocol";

const listResult = fixture.childToParent.find(
  (message) => message.type === "embed.agents.result" && message.op === "list",
);
const getResult = fixture.childToParent.find(
  (message) => message.type === "embed.agents.result" && message.op === "get",
);
const refused = fixture.childToParent.find(
  (message) => message.type === "embed.agents.refused",
);
const requests = fixture.parentToChild.filter(
  (message) => message.type === "embed.agents.request",
);

describe("omega-embed/1 agents child messages", () => {
  it("parses every agents childToParent example from the canonical fixture", () => {
    expect(listResult).toBeDefined();
    expect(getResult).toBeDefined();
    expect(refused).toBeDefined();

    const parsedList = parseChildMessage(listResult);
    expect(parsedList).toEqual(listResult);
    expect(parsedList).not.toBe(listResult);
    expect(parsedList.agents).not.toBe(listResult.agents);

    const parsedGet = parseChildMessage(getResult);
    expect(parsedGet).toEqual(getResult);
    expect(parsedGet).not.toBe(getResult);
    expect(parsedGet.agent).not.toBe(getResult.agent);

    const parsedRefused = parseChildMessage(refused);
    expect(parsedRefused).toEqual(refused);
    expect(parsedRefused).not.toBe(refused);
    expect(parsedRefused.refusal).not.toBe(refused.refusal);
  });

  it("rejects parent-to-child embed.agents.request examples", () => {
    expect(requests).toHaveLength(2);
    for (const example of requests) {
      expect(parseChildMessage(example)).toBeNull();
    }
  });

  it("drops unknown extra fields from embed.agents.result", () => {
    expect(
      parseChildMessage({
        ...listResult,
        extra: "dropped",
        token: "secret",
        agent: getResult.agent,
      }),
    ).toEqual(listResult);

    expect(
      parseChildMessage({
        ...getResult,
        extra: 42,
        agents: listResult.agents,
      }),
    ).toEqual(getResult);
  });

  it("keeps optional refusal fields (cause, message, next, docs) and drops unknown extra fields", () => {
    const withMessage = {
      type: "embed.agents.refused",
      id: "req-4",
      refusal: {
        code: "STUDIO_EMBED_NOT_READY",
        kind: "setup",
        retryable: true,
        message: "Studio is not ready yet.",
        next: "Wait for embed.gate ready.",
        docs: "docs/public-docs/reference/cli/dev.md#agents-bridge",
      },
    };
    expect(
      parseChildMessage({
        ...withMessage,
        extra: "top-level",
        refusal: {
          ...withMessage.refusal,
          stack: "Error: internal",
          secret: "nope",
        },
      }),
    ).toEqual(withMessage);

    const minimal = {
      type: "embed.agents.refused",
      id: "req-5",
      refusal: {
        code: "STUDIO_EMBED_ORIGIN_REFUSED",
        kind: "policy",
        retryable: false,
      },
    };
    expect(parseChildMessage(minimal)).toEqual(minimal);

    expect(
      parseChildMessage({
        ...refused,
        extra: true,
        refusal: { ...refused.refusal, internalCode: 99 },
      }),
    ).toEqual(refused);
  });

  it.each([
    ["missing id", { ...listResult, id: undefined }],
    ["empty id", { ...listResult, id: "" }],
    ["non-string id", { ...listResult, id: 123 }],
    ["invalid id characters", { ...listResult, id: "req 1" }],
    ["oversized id", { ...listResult, id: "a".repeat(65) }],
    ["missing op", { ...listResult, op: undefined }],
    ["unknown op", { ...listResult, op: "delete" }],
    ["list without agents", { type: "embed.agents.result", id: "req-1", op: "list" }],
    ["list with non-array agents", { ...listResult, agents: "nope" }],
    ["list with object agents", { ...listResult, agents: {} }],
    ["list with agent instead of agents", { type: "embed.agents.result", id: "req-1", op: "list", agent: getResult.agent }],
    ["get without agent", { type: "embed.agents.result", id: "req-2", op: "get" }],
    ["get with null agent", { ...getResult, agent: null }],
    ["get with array agent", { ...getResult, agent: [] }],
    ["get with string agent", { ...getResult, agent: "agt_1" }],
    ["get with agents instead of agent", { type: "embed.agents.result", id: "req-2", op: "get", agents: [] }],
  ])("returns null for malformed embed.agents.result (%s)", (_label, data) => {
    expect(parseChildMessage(data)).toBeNull();
  });

  it.each([
    ["missing id", { ...refused, id: undefined }],
    ["empty id", { ...refused, id: "" }],
    ["null id", { ...refused, id: null }],
    ["invalid id", { ...refused, id: "bad/id" }],
    ["missing refusal", { type: "embed.agents.refused", id: "req-3" }],
    ["null refusal", { ...refused, refusal: null }],
    ["array refusal", { ...refused, refusal: [] }],
    ["missing code", { ...refused, refusal: { ...refused.refusal, code: undefined } }],
    ["empty code", { ...refused, refusal: { ...refused.refusal, code: "" } }],
    ["non-string code", { ...refused, refusal: { ...refused.refusal, code: 403 } }],
  ])("returns null for malformed embed.agents.refused (%s)", (_label, data) => {
    expect(parseChildMessage(data)).toBeNull();
  });

  // Only the code decides the outcome (origin refused, not ready, ...): a
  // malformed optional field is dropped, so the user still gets the
  // refusal's own guidance instead of a generic failure.
  it.each([
    ["missing kind", "kind", undefined],
    ["empty kind", "kind", ""],
    ["missing retryable", "retryable", undefined],
    ["non-boolean retryable", "retryable", "true"],
    ["non-string cause", "cause", 123],
    ["empty cause", "cause", ""],
    ["null message", "message", null],
    ["array next", "next", []],
    ["null next", "next", null],
    ["object docs", "docs", {}],
    ["empty docs", "docs", ""],
  ])(
    "keeps a refusal readable and drops a malformed optional field (%s)",
    (_label, field, value) => {
      const parsed = parseChildMessage({
        ...refused,
        refusal: { ...refused.refusal, [field]: value },
      });
      expect(parsed).not.toBeNull();
      expect(parsed.refusal.code).toBe(refused.refusal.code);
      expect(parsed.refusal).not.toHaveProperty(field);
    },
  );

  it("keeps an origin-refused refusal readable when its next is null", () => {
    const parsed = parseChildMessage({
      type: "embed.agents.refused",
      id: refused.id,
      refusal: { code: "STUDIO_EMBED_ORIGIN_REFUSED", next: null },
    });
    expect(parsed).toEqual({
      type: "embed.agents.refused",
      id: refused.id,
      refusal: { code: "STUDIO_EMBED_ORIGIN_REFUSED" },
    });
  });
});
