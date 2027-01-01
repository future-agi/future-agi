// The step-up call chain behind the dialog: the server step-up first (it
// returns no key), then exactly one session exchange whose new key is the
// token handed back. Nothing is kept or logged.
import { afterEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";

import { createStepUp, readStepUpMethods } from "../reauth-stepup";

const TOKEN = "omega_delegate_fixture.token";
const OPTIONS = { challenge: "abc", session_id: "sess-1" };
const CREDENTIAL = { id: "cred", response: {} };

const harness = (overrides = {}) => {
  const calls = [];
  const post = vi.fn(async (url, body) => {
    calls.push({ url, body });
    if (url === "/accounts/step-up/passkey/options/") return { data: OPTIONS };
    return { data: { auth_time: 1700000000 } };
  });
  const mint = vi.fn(async () => ({ token: TOKEN, tokens: [TOKEN] }));
  const startAuthentication = vi.fn(async () => CREDENTIAL);
  const stepUp = createStepUp({
    post,
    mint,
    startAuthentication,
    ...overrides,
  });
  return { calls, post, mint, startAuthentication, stepUp };
};

describe("password step-up", () => {
  afterEach(() => vi.restoreAllMocks());

  it("posts the password, then mints exactly one key, and returns it", async () => {
    const { calls, mint, stepUp } = harness();

    const result = await stepUp.password("hunter2");

    expect(calls).toEqual([
      { url: "/accounts/step-up/password/", body: { password: "hunter2" } },
    ]);
    expect(mint).toHaveBeenCalledTimes(1);
    expect(result).toEqual({ state: "done", token: TOKEN });
  });

  it("never sends a reason, an SSO field or anything but the password", async () => {
    const { calls, stepUp } = harness();
    await stepUp.password("pw", { reason: "commands.run" });
    expect(Object.keys(calls[0].body)).toEqual(["password"]);
  });

  it.each([
    ["a 429", { statusCode: 429 }],
    ["a 400", { statusCode: 400 }],
    ["a 401", { response: { status: 401 } }],
    ["a network error", new Error("Network Error")],
  ])("answers failed for %s and mints nothing", async (_label, error) => {
    const { mint, stepUp } = harness({
      post: vi.fn(async () => {
        throw error;
      }),
    });
    expect(await stepUp.password("pw")).toEqual({ state: "failed" });
    expect(mint).not.toHaveBeenCalled();
  });

  it("answers failed, with no token, when the exchange fails", async () => {
    const { stepUp } = harness({
      mint: vi.fn(async () => {
        throw new Error("exchange refused");
      }),
    });
    expect(await stepUp.password("pw")).toEqual({ state: "failed" });
  });

  it("refuses an empty password without calling the server", async () => {
    const { post, stepUp } = harness();
    expect(await stepUp.password("")).toEqual({ state: "failed" });
    expect(post).not.toHaveBeenCalled();
  });

  it("returns nothing after the signal aborts, and drops the minted key", async () => {
    const controller = new AbortController();
    const { stepUp } = harness({
      mint: vi.fn(async () => {
        controller.abort();
        return { token: TOKEN, tokens: [TOKEN] };
      }),
    });
    const result = await stepUp.password("pw", { signal: controller.signal });
    expect(result).toEqual({ state: "failed" });
    expect(JSON.stringify(result)).not.toContain(TOKEN);
  });
});

describe("passkey step-up", () => {
  it("fetches options, runs the browser ceremony, posts the credential with the session id, then mints once", async () => {
    const { calls, mint, startAuthentication, stepUp } = harness();

    const result = await stepUp.passkey();

    expect(calls).toEqual([
      { url: "/accounts/step-up/passkey/options/", body: {} },
      {
        url: "/accounts/step-up/passkey/",
        body: { credential: CREDENTIAL, session_id: "sess-1" },
      },
    ]);
    expect(startAuthentication).toHaveBeenCalledWith({ optionsJSON: OPTIONS });
    expect(mint).toHaveBeenCalledTimes(1);
    expect(result).toEqual({ state: "done", token: TOKEN });
  });

  it("answers failed when the person dismisses the browser prompt, with no mint", async () => {
    const { mint, stepUp } = harness({
      startAuthentication: vi.fn(async () => {
        throw Object.assign(new Error("denied"), { name: "NotAllowedError" });
      }),
    });
    expect(await stepUp.passkey()).toEqual({ state: "failed" });
    expect(mint).not.toHaveBeenCalled();
  });

  it("answers failed on a 429 from the verify call", async () => {
    const { mint, stepUp } = harness({
      post: vi.fn(async (url) => {
        if (url.endsWith("options/")) return { data: OPTIONS };
        throw { statusCode: 429 };
      }),
    });
    expect(await stepUp.passkey()).toEqual({ state: "failed" });
    expect(mint).not.toHaveBeenCalled();
  });
});

describe("passkey support", () => {
  it("is offered only where the browser supports WebAuthn", () => {
    expect(
      createStepUp({ browserSupportsWebAuthn: () => true }).passkeySupported(),
    ).toBe(true);
    expect(
      createStepUp({ browserSupportsWebAuthn: () => false }).passkeySupported(),
    ).toBe(false);
  });
});

describe("what a session can step up with", () => {
  afterEach(() => vi.restoreAllMocks());
  const refused = (code) =>
    vi.spyOn(axios, "get").mockRejectedValue({ statusCode: 403, code });

  it("is nothing in a session the organization's single sign-on started", async () => {
    refused("saml_scoped_session");
    await expect(readStepUpMethods()).resolves.toEqual({
      password: false,
      passkey: false,
      singleSignOn: true,
    });
  });

  it("stays unknown after any other refusal", async () => {
    refused("permission_denied");
    await expect(readStepUpMethods()).rejects.toMatchObject({
      code: "permission_denied",
    });
  });
});
