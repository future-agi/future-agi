import { describe, expect, it } from "vitest";

import { parseChildMessage, reauthedMessage } from "../protocol";

const DOC = "AAECAwQFBgcICQoLDA0ODw";
const REQ = "00112233445566778899aabbccddeeff";
const ask = {
  type: "embed.reauth",
  protocol: "omega-embed/1",
  doc: DOC,
  request: REQ,
  reason: "commands.run",
};

describe("embed.reauth from the child", () => {
  it("reads the published shape and nothing else", () => {
    expect(parseChildMessage(ask)).toEqual(ask);
    expect(parseChildMessage({ ...ask, extra: 1 })).toBeNull();
  });

  it.each([
    ["no doc", { doc: undefined }],
    ["a malformed doc", { doc: "short" }],
    ["no request", { request: undefined }],
    ["an uppercase request", { request: REQ.toUpperCase() }],
    ["a short request", { request: REQ.slice(1) }],
    ["no protocol", { protocol: undefined }],
    ["another protocol", { protocol: "omega-embed/2" }],
    ["no reason", { reason: undefined }],
    ["a non-string reason", { reason: 3 }],
    ["an empty reason", { reason: "" }],
    ["an oversized reason", { reason: "x".repeat(65) }],
  ])("is no message with %s", (_label, change) => {
    const data = { ...ask, ...change };
    for (const key of Object.keys(data)) {
      if (data[key] === undefined) delete data[key];
    }
    expect(parseChildMessage(data)).toBeNull();
  });

  it("keeps an unknown but well-formed reason, so the bridge can answer it failed", () => {
    expect(parseChildMessage({ ...ask, reason: "deployments.delete" })).toEqual(
      { ...ask, reason: "deployments.delete" },
    );
  });
});

describe("embed.reauthed to the child", () => {
  it("carries a token only for done", () => {
    expect(reauthedMessage(DOC, REQ, "done", "tok")).toEqual({
      type: "embed.reauthed",
      doc: DOC,
      request: REQ,
      state: "done",
      token: "tok",
    });
    for (const state of ["cancelled", "failed"]) {
      expect(reauthedMessage(DOC, REQ, state, "tok")).toEqual({
        type: "embed.reauthed",
        doc: DOC,
        request: REQ,
        state,
      });
    }
  });

  it("is no message for done without a token or for an unknown state", () => {
    expect(reauthedMessage(DOC, REQ, "done")).toBeNull();
    expect(reauthedMessage(DOC, REQ, "done", "")).toBeNull();
    expect(reauthedMessage(DOC, REQ, "maybe", "tok")).toBeNull();
  });
});
