import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { describe, expect, it } from "vitest";
import * as projection from "../saml-telemetry-urls";
// The hooks also run the embed scrubber after the projection, so the executed
// initialization needs those functions too.
import * as embedGuard from "src/sections/omega/embed/telemetry/guard";
import * as embedSdkGuards from "src/sections/omega/embed/telemetry/sdk-guards";

const main = readFileSync("src/main.jsx", "utf8");
const start = main.indexOf("Sentry.init({");
const end = main.indexOf("\n});", start) + "\n});".length;
const marked = "https://app.invalid/dashboard?keep=1&saml_code=example";
const clean = "https://app.invalid/dashboard?keep=1";

// Execute the shipped initialization, replacing only the SDK boundary. This
// checks that each configured callback actually uses the shared projection.
function sentryOptions() {
  let options;
  // Replace only the build-time release value for this browserless execution.
  const source = main
    .slice(start, end)
    .replace("import.meta.env.VITE_APP_VERSION", "undefined");
  runInNewContext(source, {
    ...embedGuard,
    ...embedSdkGuards,
    ...projection,
    Sentry: {
      init(value) {
        options = value;
      },
      browserTracingIntegration: (value) => ({ name: "Tracing", ...value }),
    },
    SENTRY_DSN: "",
    CURRENT_ENVIRONMENT: "local",
    HOST_API: "https://api.invalid",
    sentryTracesSampleRate: 0.1,
    SENTRY_IGNORE_ERRORS: [],
  });
  return options;
}

describe("Sentry callback URL configuration", () => {
  it("projects navigation breadcrumbs before buffering", () => {
    const options = sentryOptions();
    expect(
      options.beforeBreadcrumb({ data: { from: marked, to: "/ordinary" } }),
    ).toEqual({ data: { from: clean, to: "/ordinary" } });
  });

  it("projects error URLs while retaining ordinary diagnostics", () => {
    const options = sentryOptions();
    expect(
      options.beforeSend({
        message: marked,
        request: { url: marked },
        extra: { counter: 2 },
      }),
    ).toEqual({
      message: clean,
      request: { url: clean },
      extra: { counter: 2 },
    });
  });

  it.each([
    "/node_modules/.vite/deps/chunk.js",
    "/assets/recording-registry.js",
    "/assets/session-recording.js",
    "/assets/rrweb-compiled.js",
  ])("retains the existing error filter for %s", (filename) => {
    expect(
      sentryOptions().beforeSend({
        exception: { values: [{ stacktrace: { frames: [{ filename }] } }] },
      }),
    ).toBeNull();
  });

  it("projects transaction URLs", () => {
    expect(
      sentryOptions().beforeSendTransaction({
        type: "transaction",
        transaction: marked,
        spans: [{ description: marked }],
      }),
    ).toEqual({
      type: "transaction",
      transaction: clean,
      spans: [{ description: clean }],
    });
  });

  it("projects standalone span URLs", () => {
    expect(
      sentryOptions().beforeSendSpan({
        description: marked,
        attributes: { "url.full": marked, duration: 2 },
      }),
    ).toEqual({
      description: clean,
      attributes: { "url.full": clean, duration: 2 },
    });
  });

  it("leaves Replay registration to the post-paint effect", () => {
    expect(
      sentryOptions().integrations.find(
        (integration) => integration.name === "Replay",
      ),
    ).toBeUndefined();
  });

  it("projects Replay metadata through the configured event processor", () => {
    const integration = sentryOptions().integrations.find(
      (item) => item.name === "SamlUrlPrivacy",
    );
    expect(
      integration.processEvent({ type: "replay_event", urls: [marked] }),
    ).toEqual({ type: "replay_event", urls: [clean] });
  });

  it("projects sampling headers through the configured transport hook", () => {
    const integration = sentryOptions().integrations.find(
      (item) => item.name === "SamlUrlPrivacy",
    );
    let hook;
    integration.setup({
      on(name, callback) {
        expect(name).toBe("beforeEnvelope");
        hook = callback;
      },
    });
    const envelope = [{ trace: { transaction: marked, sampled: "true" } }, []];
    hook(envelope);
    expect(envelope[0]).toEqual({
      trace: { transaction: clean, sampled: "true" },
    });
  });
});

// A sign-in redirect's one-time code has the handoff exchange's shape: 43
// URL-safe base64 characters. Synthetic, never issued.
const handoffCode = `FAKE${"0".repeat(39)}`;

describe("Sentry one-time sign-in code configuration", () => {
  const opened = `https://app.invalid/dashboard/develop?code=${handoffCode}&kind=sso&is_new_user=false&keep=1`;
  const scrubbed =
    "https://app.invalid/dashboard/develop?code=auth-secret-redacted&kind=sso&is_new_user=false&keep=1";

  it("removes the code from error URLs, breadcrumbs and transactions", () => {
    const options = sentryOptions();
    expect(
      options.beforeSend({
        message: opened,
        request: { url: opened },
        extra: { counter: 2 },
      }),
    ).toEqual({
      message: scrubbed,
      request: { url: scrubbed },
      extra: { counter: 2 },
    });
    expect(
      options.beforeBreadcrumb({ data: { from: opened, to: "/ordinary" } }),
    ).toEqual({ data: { from: scrubbed, to: "/ordinary" } });
    const sent = JSON.stringify(
      options.beforeSendTransaction({
        type: "transaction",
        transaction: "/dashboard/develop",
        spans: [{ description: opened, data: { "url.full": opened } }],
      }),
    );
    expect(sent).not.toContain(handoffCode);
    expect(
      options.beforeSendSpan({ attributes: { "url.full": opened } }),
    ).toEqual({ attributes: { "url.full": scrubbed } });
  });

  it("removes a code carried inside an encoded return address", () => {
    const encoded = `https://app.invalid/auth/jwt/login?returnTo=${encodeURIComponent(
      `/dashboard/develop?code=${handoffCode}&kind=sso`,
    )}`;
    const sent = sentryOptions().beforeSend({ request: { url: encoded } });
    expect(sent.request.url).not.toContain(handoffCode);
    expect(sent.request.url).toContain("kind%3Dsso");
  });

  it.each([
    "https://app.invalid/dashboard/develop?code=python&state=open",
    `https://app.invalid/dashboard/develop?code=${handoffCode}0&kind=sso`,
    "https://app.invalid/callback?code=4%2F0Aprovider-code&state=kept",
  ])("keeps an ordinary code= value in %s", (url) => {
    expect(sentryOptions().beforeSend({ request: { url } })).toEqual({
      request: { url },
    });
  });
});
