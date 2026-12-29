import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it, expect, vi } from "vitest";
import { guardSentryTransport } from "../telemetry/sentry-replay-transport";
import { redactEmbedSecrets, scrubEmbedSecrets } from "../telemetry/guard";
import {
  sentryBeforeBreadcrumb,
  sentryScrubEvent,
  sentryShouldTraceRequest,
} from "../telemetry/sdk-guards";

const currentDir = path.dirname(fileURLToPath(import.meta.url));

describe("main.jsx embed telemetry guard wiring", () => {
  it("wires guardSentryTransport, sentryShouldTraceRequest, sentryBeforeBreadcrumb, sentryScrubEvent, and scrubEmbedSecrets in main.jsx", () => {
    const mainSource = fs.readFileSync(
      path.resolve(currentDir, "../../../../main.jsx"),
      "utf8",
    );
    expect(mainSource).toContain("guardSentryTransport");
    expect(mainSource).toContain("redactEmbedSecrets");
    expect(mainSource).toContain("scrubEmbedSecrets");
    expect(mainSource).toContain("sentryBeforeBreadcrumb");
    expect(mainSource).toContain("sentryScrubEvent");
    expect(mainSource).toContain("sentryShouldTraceRequest");
  });

  it("scrubs connect fragments and blocks loopback local-server tracing before reaching Sentry transport", async () => {
    const secretUrl =
      "https://app.example.com/dashboard/studio#connect=http://127.0.0.1:4312&t=secret-connect-token-xyz";
    const redacted = redactEmbedSecrets(secretUrl);
    expect(redacted).not.toContain("secret-connect-token-xyz");
    expect(redacted).not.toContain("127.0.0.1:4312");

    expect(sentryShouldTraceRequest("http://127.0.0.1:4312/health")).toBe(
      false,
    );

    const crumb = sentryBeforeBreadcrumb({
      category: "navigation",
      data: { to: secretUrl },
    });
    expect(JSON.stringify(crumb)).not.toContain("secret-connect-token-xyz");

    const scrubbedEvent = sentryScrubEvent({
      request: { url: secretUrl },
      extra: { target: "http://127.0.0.1:4312/api" },
    });
    expect(JSON.stringify(scrubbedEvent)).not.toContain(
      "secret-connect-token-xyz",
    );

    const scrubbedSpan = scrubEmbedSecrets({
      description: secretUrl,
    });
    expect(JSON.stringify(scrubbedSpan)).not.toContain(
      "secret-connect-token-xyz",
    );

    const innerSend = vi.fn().mockResolvedValue({ statusCode: 200 });
    const guarded = guardSentryTransport({ send: innerSend });
    await guarded.send([
      { dsn: "https://example@sentry.io/1" },
      [
        [
          { type: "event" },
          { message: `failed connecting to ${secretUrl}` },
        ],
      ],
    ]);
    expect(innerSend).toHaveBeenCalledTimes(1);
    const sentPayload = JSON.stringify(innerSend.mock.calls[0][0]);
    expect(sentPayload).not.toContain("secret-connect-token-xyz");
  });
});
