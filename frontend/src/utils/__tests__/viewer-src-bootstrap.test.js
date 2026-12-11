import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { describe, expect, it, vi } from "vitest";
import * as projection from "../saml-telemetry-urls";
import * as insights from "../insights-telemetry";
import * as linkEvents from "../replay-link-events";

const main = readFileSync("src/main.jsx", "utf8");
const start = main.indexOf("Sentry.init({");
const end = main.indexOf("\n});", start) + "\n});".length;

// Execute the shipped initialization with the real scrubbers, replacing only
// the SDK boundary (as saml-telemetry-bootstrap.test.js does). `hooks`
// replaces imported functions, for example with spies.
function sentryOptions(hooks = {}) {
  let options;
  const source = main
    .slice(start, end)
    .replace("import.meta.env.VITE_APP_VERSION", "undefined");
  runInNewContext(source, {
    ...projection,
    ...insights,
    ...linkEvents,
    ...hooks,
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

// Synthetic signed document URL, and the Office viewer address the document
// preview (PdfPreviewDrawer.jsx) loads with it.
const documentUrl = "https://files.example.test/doc/report.docx?sig=synth-sig";
const viewer = `https://view.officeapps.live.com/op/embed.aspx?src=${encodeURIComponent(documentUrl)}`;
const filtered = `https://view.officeapps.live.com/op/embed.aspx?src=${linkEvents.FILTERED_URL_MARKER}`;

describe("Office viewer src in the configured Sentry callbacks", () => {
  it("filters it in a span (beforeSendSpan)", () => {
    const span = sentryOptions().beforeSendSpan({
      op: "resource.iframe",
      description: viewer,
      data: {
        "url.full": viewer,
        "server.address": "view.officeapps.live.com",
      },
    });
    expect(span).toEqual({
      op: "resource.iframe",
      description: filtered,
      data: {
        "url.full": filtered,
        "server.address": "view.officeapps.live.com",
      },
    });
  });

  it("filters it in a transaction's spans (beforeSendTransaction)", () => {
    const event = sentryOptions().beforeSendTransaction({
      type: "transaction",
      transaction: "/dashboard/datasets",
      spans: [
        { op: "resource.iframe", description: viewer },
        { op: "resource.script", description: "/assets/index.js" },
      ],
    });
    expect(event).toEqual({
      type: "transaction",
      transaction: "/dashboard/datasets",
      spans: [
        { op: "resource.iframe", description: filtered },
        { op: "resource.script", description: "/assets/index.js" },
      ],
    });
  });

  it("filters it anywhere in an error event (beforeSend)", () => {
    const navigation = {
      category: "navigation",
      data: { from: "/dashboard", to: "/dashboard/datasets" },
    };
    const event = sentryOptions().beforeSend({
      message: `Preview failed for ${viewer}`,
      exception: { values: [{ type: "Error", value: `No frame: ${viewer}` }] },
      breadcrumbs: [
        {
          category: "console",
          message: `opening ${viewer}`,
          data: { logger: "console", arguments: [`opening ${viewer}`] },
        },
        navigation,
      ],
      contexts: { preview: { url: viewer } },
      request: { url: "https://app.invalid/dashboard/datasets" },
    });
    expect(event).toEqual({
      message: `Preview failed for ${filtered}`,
      exception: {
        values: [{ type: "Error", value: `No frame: ${filtered}` }],
      },
      breadcrumbs: [
        {
          category: "console",
          message: `opening ${filtered}`,
          data: { logger: "console", arguments: [`opening ${filtered}`] },
        },
        navigation,
      ],
      contexts: { preview: { url: filtered } },
      request: { url: "https://app.invalid/dashboard/datasets" },
    });
    expect(JSON.stringify(event)).not.toContain("synth-sig");
  });

  it("filters a recorded breadcrumb in the error event that sends it", () => {
    const options = sentryOptions();
    const breadcrumb = options.beforeBreadcrumb({
      category: "console",
      message: `opening ${viewer}`,
    });
    const event = options.beforeSend({ breadcrumbs: [breadcrumb] });
    expect(event.breadcrumbs).toEqual([
      { category: "console", message: `opening ${filtered}` },
    ]);
  });

  it("passes spans and events without the viewer URL through unchanged", () => {
    const options = sentryOptions();
    // The same path on another host is not the viewer.
    const span = {
      op: "resource.other",
      description: `https://example.test/op/embed.aspx?src=${encodeURIComponent(documentUrl)}`,
      data: { "url.full": "https://app.invalid/dashboard?keep=1" },
    };
    expect(options.beforeSendSpan(span)).toEqual(span);
    expect(linkEvents.withoutViewerSrc(span)).toBe(span);
    const event = {
      message: "Preview failed",
      breadcrumbs: [
        { category: "navigation", data: { from: "/a", to: "/b" } },
      ],
    };
    expect(options.beforeSend(event)).toEqual(event);
    expect(linkEvents.withoutViewerSrc(event)).toBe(event);
  });

  it.each([
    ["beforeSendSpan", "scrubInsightsSpan"],
    ["beforeSendTransaction", "scrubInsightsEvent"],
    ["beforeSend", "scrubInsightsEvent"],
  ])("runs %s's viewer filter after %s", (hook, last) => {
    const scrub = vi.fn(insights[last]);
    const filter = vi.fn(linkEvents.withoutViewerSrc);
    const options = sentryOptions({ [last]: scrub, withoutViewerSrc: filter });
    const result = options[hook]({ description: viewer });
    expect(filter).toHaveBeenCalledWith(scrub.mock.results[0].value);
    expect(result).toBe(filter.mock.results[0].value);
    expect(result.description).toBe(filtered);
  });
});

// Static `import ... from "x"` and `export ... from "x"` specifiers of a file.
const STATIC_IMPORT =
  /(?:^|[\s;}])(?:import|export)\s+(?:[\w$*{}\s,]+?\s+from\s*)?["']([^"'\n]+)["']/g;
const importsOf = (file) =>
  [...readFileSync(file, "utf8").matchAll(STATIC_IMPORT)].map(
    (match) => match[1],
  );

describe("the viewer filter at startup", () => {
  it("adds no Replay or other module to main.jsx's static imports", () => {
    const startup = importsOf("src/main.jsx");
    expect(startup).toContain("./utils/replay-link-events");
    // The filter's module imports only the replay policy constants, which
    // import nothing.
    expect(importsOf("src/utils/replay-link-events.js")).toEqual([
      "./sessionReplayPolicy",
    ]);
    expect(importsOf("src/utils/sessionReplayPolicy.js")).toEqual([]);
    // Sentry Replay still loads only through main.jsx's dynamic import.
    expect(startup).not.toContain("./utils/sentry-replay");
    expect(main).toContain('import("./utils/sentry-replay")');
  });
});
