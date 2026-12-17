import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { htmlTreeAsString } from "@sentry/core";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as projection from "../saml-telemetry-urls";
import * as insights from "../insights-telemetry";
import * as embedGuard from "src/sections/omega/embed/telemetry/guard";
import * as embedGuards from "src/sections/omega/embed/telemetry/sdk-guards";
import { guardSentryTransport } from "src/sections/omega/embed/telemetry/sentry-replay-transport";
import * as linkEvents from "../replay-link-events";
import * as sentryPrivacy from "../sentry-privacy";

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
    ...embedGuard,
    ...embedGuards,
    guardSentryTransport,
    ...linkEvents,
    ...sentryPrivacy,
    ...hooks,
    Sentry: {
      init(value) {
        options = value;
      },
      reactRouterV6BrowserTracingIntegration: (value) => ({
        name: "Tracing",
        ...value,
      }),
      spotlightBrowserIntegration: () => ({ name: "Spotlight" }),
      makeFetchTransport: (value) => value,
    },
    React: { useEffect() {} },
    useLocation() {},
    useNavigationType() {},
    createRoutesFromChildren() {},
    matchRoutes() {},
    SENTRY_SPOTLIGHT_ENABLED: false,
    SENTRY_DSN: "",
    CURRENT_ENVIRONMENT: "local",
    HOST_API: "https://api.invalid",
    sentryTracesSampleRate: 0.1,
    SENTRY_IGNORE_ERRORS: [],
  });
  return options;
}

// Synthetic document URL, and the Office viewer address the document preview
// (PdfPreviewDrawer.jsx) loads with it. The synthetic addresses here use
// parameters no earlier URL filter removes, so each result shows this
// module's filtering whether or not such a filter runs first. Signed
// addresses appear in two cases only: one sends just what such a filter
// keeps, and one checks only that the signature is not sent.
const documentUrl = "https://files.example.test/doc/report.docx?version=7";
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
    expect(JSON.stringify(event)).not.toContain("files.example.test");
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
    expect(linkEvents.withoutDocumentAddresses(span)).toBe(span);
    const event = {
      message: "Preview failed",
      breadcrumbs: [
        { category: "navigation", data: { from: "/a", to: "/b" } },
      ],
    };
    expect(options.beforeSend(event)).toEqual(event);
    expect(linkEvents.withoutDocumentAddresses(event)).toBe(event);
  });

  it.each([
    ["beforeSendSpan", "scrubInsightsSpan"],
    ["beforeSendTransaction", "scrubInsightsEvent"],
    ["beforeSend", "scrubInsightsEvent"],
  ])("runs %s's address filter after %s", (hook, last) => {
    const scrub = vi.fn(insights[last]);
    const filter = vi.fn(linkEvents.withoutDocumentAddresses);
    const options = sentryOptions({
      [last]: scrub,
      withoutDocumentAddresses: filter,
    });
    const result = options[hook]({ description: viewer });
    expect(filter).toHaveBeenCalledWith(scrub.mock.results[0].value);
    expect(result).toBe(filter.mock.results[0].value);
    expect(result.description).toBe(filtered);
  });
});

describe("previewed document addresses in the configured Sentry callbacks", () => {
  const marker = linkEvents.FILTERED_URL_MARKER;
  // Synthetic address of a previewed PDF, which pdf.js fetches.
  const previewed = "https://files.example.test/doc/preview.pdf?version=p17";
  const bare = "https://files.example.test/doc/preview.pdf";
  // The fetch span Sentry records when pdf.js loads the document: its name
  // without the query, its URL fields, and the query on its own.
  const fetchSpan = (url) => ({
    op: "http.client",
    description: `GET ${url.split("?")[0]}`,
    data: {
      url,
      "http.url": url,
      "http.query": url.slice(url.indexOf("?")),
      "server.address": "files.example.test",
    },
  });

  it("filters the address of an open preview", () => {
    const options = sentryOptions();
    // Before the preview opens, the address is sent as it is.
    expect(options.beforeSendSpan(fetchSpan(previewed))).toEqual(
      fetchSpan(previewed),
    );

    const close = linkEvents.notePreviewedDocument(previewed);
    expect(options.beforeSendSpan(fetchSpan(previewed))).toEqual({
      op: "http.client",
      description: `GET ${marker}`,
      data: {
        url: marker,
        "http.url": marker,
        "http.query": marker,
        "server.address": "files.example.test",
      },
    });
    close();
  });

  it("filters a transaction with pdf.js's fetch span sent after the preview closes", () => {
    const address = "https://files.example.test/doc/closed.pdf?version=c27";
    const options = sentryOptions();
    const close = linkEvents.notePreviewedDocument(address);
    // pdf.js fetches the document while the preview is open; the page's
    // transaction, with that fetch span, is sent once the preview has closed.
    const span = fetchSpan(address);
    close();
    const transaction = options.beforeSendTransaction({
      type: "transaction",
      transaction: "/dashboard/datasets",
      spans: [span],
    });
    expect(transaction.spans).toEqual([
      {
        op: "http.client",
        description: `GET ${marker}`,
        data: {
          url: marker,
          "http.url": marker,
          "http.query": marker,
          "server.address": "files.example.test",
        },
      },
    ]);
    expect(JSON.stringify(transaction)).not.toContain("closed.pdf");
  });

  it("filters the address percent-encoded once, in an error event", () => {
    const close = linkEvents.notePreviewedDocument(previewed);
    const event = sentryOptions().beforeSend({
      message: `Preview failed: https://viewer.example.test/?file=${encodeURIComponent(previewed)}`,
      breadcrumbs: [{ category: "fetch", data: { url: previewed } }],
    });
    close();
    expect(event).toEqual({
      message: `Preview failed: https://viewer.example.test/?file=${marker}`,
      breadcrumbs: [{ category: "fetch", data: { url: marker } }],
    });
  });

  it("keeps unrelated URLs, including longer paths that start the same way", () => {
    const close = linkEvents.notePreviewedDocument(previewed);
    const options = sentryOptions();
    for (const url of [
      "https://files.example.test/doc/other.pdf?version=o22",
      `${bare}2?version=o22`,
      `${bare}.bak?version=o22`,
      `${bare}/page?version=o22`,
    ]) {
      expect(options.beforeSendSpan(fetchSpan(url))).toEqual(fetchSpan(url));
    }
    close();
  });

  it("filters a signed address once an earlier filter has removed its signature", () => {
    const options = sentryOptions();
    const signed =
      "https://files.example.test/doc/a.pdf?Expires=1&Signature=sigval-a1";
    // What reaches this filter after a URL filter that drops signature
    // parameters and keeps the rest of the query.
    const kept = "https://files.example.test/doc/a.pdf?Expires=1";
    const close = linkEvents.notePreviewedDocument(signed);
    expect(
      options.beforeSendSpan({
        op: "http.client",
        description: `GET ${kept}`,
        data: { url: kept, "http.url": kept },
      }),
    ).toEqual({
      op: "http.client",
      description: `GET ${marker}`,
      data: { url: marker, "http.url": marker },
    });
    expect(
      options.beforeSend({
        breadcrumbs: [{ category: "fetch", data: { url: kept } }],
      }),
    ).toEqual({ breadcrumbs: [{ category: "fetch", data: { url: marker } }] });
    close();
  });

  it("replaces an address sent as noted whole, a quote in its query too", () => {
    const options = sentryOptions();
    const address =
      "https://files.example.test/doc/quote.pdf?name=o'brien&token=t1";
    const close = linkEvents.notePreviewedDocument(address);
    const span = options.beforeSendSpan({
      op: "http.client",
      description: `GET ${address}`,
      data: { url: address },
    });
    const event = options.beforeSend({
      message: `Preview failed for ${address} after 3 tries`,
    });
    close();
    expect(span.description).toBe(`GET ${marker}`);
    expect(span.data.url).toBe(marker);
    expect(event.message).toBe(`Preview failed for ${marker} after 3 tries`);
    for (const value of [span, event]) {
      expect(JSON.stringify(value)).not.toContain("brien");
      expect(JSON.stringify(value)).not.toContain("t1");
    }
  });

  it("matches a relative address as it resolved when noted", () => {
    const origin = window.location.origin;
    window.history.replaceState(null, "", "/first/page");
    const close = linkEvents.notePreviewedDocument("doc/rel.pdf?version=n4");
    // The page moves on, and the pattern is rebuilt.
    window.history.replaceState(null, "", "/second/page");
    linkEvents.notePreviewedDocument(
      "https://files.example.test/doc/rebuild.pdf?version=n5",
    )();
    const noted = `${origin}/first/doc/rel.pdf?version=n4`;
    expect(linkEvents.withoutDocumentAddresses({ url: noted })).toEqual({
      url: marker,
    });
    close();
    window.history.replaceState(null, "", "/");
  });

  it("keeps a signed previewed address's signature out", () => {
    const signature = "sigval-core-9";
    const signed = `https://files.example.test/doc/signed.pdf?X-Amz-Signature=${signature}&version=s9`;
    const close = linkEvents.notePreviewedDocument(signed);
    const span = sentryOptions().beforeSendSpan(fetchSpan(signed));
    close();
    expect(JSON.stringify(span)).not.toContain(signature);
  });

  it("keeps at most KEEP_CLOSED_PREVIEWS closed addresses, oldest out first", () => {
    expect(linkEvents.KEEP_CLOSED_PREVIEWS).toBe(20);
    const options = sentryOptions();
    const sent = (address) =>
      options.beforeSendSpan({ description: address }).description;
    const addresses = Array.from(
      { length: 25 },
      (_, n) => `https://files.example.test/doc/kept-${n}.pdf?version=k${n}`,
    );
    addresses.forEach((address, n) => {
      linkEvents.notePreviewedDocument(address)();
      expect(linkEvents.closedPreviewCount()).toBeLessThanOrEqual(20);
      // The address just closed is still filtered.
      expect(sent(address)).toBe(marker);
      if (n >= 20) {
        // The 21st and later push the oldest one out.
        expect(linkEvents.closedPreviewCount()).toBe(20);
        expect(sent(addresses[n - 20])).toBe(addresses[n - 20]);
      }
    });
    // The last 20 are kept, and nothing older.
    expect(addresses.slice(0, 5).map(sent)).toEqual(addresses.slice(0, 5));
    expect(addresses.slice(5).map(sent)).toEqual(Array(20).fill(marker));
  });
});

describe("addresses the document preview does not record", () => {
  const marker = linkEvents.FILTERED_URL_MARKER;

  it("does not record a data: URL", () => {
    const options = sentryOptions();
    const dataUrl = "data:application/pdf;base64,JVBERi0xLjQKJcOkw7zDtsOf";
    const count = linkEvents.closedPreviewCount();
    expect(linkEvents.notePreviewedDocument(dataUrl)).toBeUndefined();
    expect(linkEvents.closedPreviewCount()).toBe(count);
    expect(linkEvents.withoutDocumentAddresses({ description: dataUrl })).toEqual({
      description: dataUrl,
    });
    expect(options.beforeSendSpan({ description: dataUrl })).toEqual({
      description: marker,
    });
  });

  it("does not record an address whose forms are all over 2048 characters", () => {
    const options = sentryOptions();
    const long = `https://files.example.test/doc/${"a".repeat(2048)}.pdf`;
    expect(linkEvents.notePreviewedDocument(long)).toBeUndefined();
    expect(options.beforeSendSpan({ description: long })).toEqual({
      description: long,
    });
  });

  it("records only the short forms of an address over 2048 characters", () => {
    const options = sentryOptions();
    // A presigned-style address: a short path and a long query, here of
    // parameters no earlier URL filter removes.
    const path = "https://files.example.test/doc/big.pdf";
    const longQuery = `?v=${"p".repeat(3000)}`;
    const close = linkEvents.notePreviewedDocument(`${path}${longQuery}`);
    expect(close).toBeTypeOf("function");
    const span = options.beforeSendSpan({
      op: "http.client",
      description: `GET ${path}`,
      data: { url: `${path}?version=b1`, "http.query": longQuery },
    });
    close();
    expect(span.description).toBe(`GET ${marker}`);
    expect(span.data.url).toBe(marker);
    // The whole address and its query are over 2048 characters, so neither
    // is recorded: the query on its own is sent as it is.
    expect(span.data["http.query"]).toBe(longQuery);
  });

  it("records an address that cannot be percent-encoded without throwing", () => {
    const options = sentryOptions();
    // A lone surrogate, which encodeURIComponent cannot encode.
    const lone = String.fromCharCode(0xd800);
    const address = `https://files.example.test/doc/odd${lone}.pdf?version=u1`;
    let close;
    expect(() => {
      close = linkEvents.notePreviewedDocument(address);
    }).not.toThrow();
    // Matched as written, and every hook still returns a value.
    expect(options.beforeSendSpan({ description: address })).toEqual({
      description: marker,
    });
    expect(options.beforeSend({ message: `failed: ${address}` })).toEqual({
      message: `failed: ${marker}`,
    });
    expect(
      options.beforeSendTransaction({ type: "transaction", spans: [] }),
    ).toEqual({ type: "transaction", spans: [] });
    expect(() => close()).not.toThrow();
  });
});

describe("a value the address filter cannot read in full", () => {
  const marker = linkEvents.FILTERED_URL_MARKER;
  const address = "https://files.example.test/doc/unread.pdf?version=x1";
  // An object holding the address beside a field that throws when read. The
  // earlier scrubbers copy only the levels above it, so the throw happens in
  // the address filter. For an error event it sits one level inside a
  // context: the error report URL step copies each context's first level
  // only, while it walks every level of extra data and would read it first.
  const unreadable = () => ({
    note: address,
    get broken() {
      throw new Error("unreadable");
    },
  });

  it("fails closed in each hook: no recorded address, and a value back", () => {
    const close = linkEvents.notePreviewedDocument(address);
    const options = sentryOptions();

    const span = options.beforeSendSpan({
      op: "http.client",
      description: `GET ${address}`,
      data: { url: address, meta: unreadable() },
    });
    expect(span.description).toBe(`GET ${marker}`);
    expect(span).toEqual({
      op: "http.client",
      description: `GET ${marker}`,
      data: { url: marker, meta: { note: marker } },
    });

    const transaction = options.beforeSendTransaction({
      type: "transaction",
      transaction: "/dashboard/datasets",
      spans: [{ description: address, data: { meta: unreadable() } }],
    });
    expect(transaction.spans[0].description).toBe(marker);
    expect(transaction).toEqual({
      type: "transaction",
      transaction: "/dashboard/datasets",
      spans: [{ description: marker, data: { meta: { note: marker } } }],
    });

    const event = options.beforeSend({
      message: `Preview failed: ${address}`,
      contexts: { preview: { meta: unreadable() } },
    });
    expect(event.message).toBe(`Preview failed: ${marker}`);
    expect(event).toEqual({
      message: `Preview failed: ${marker}`,
      contexts: { preview: { meta: { note: marker } } },
    });
    close();
  });

  it("returns an empty object for a value it cannot read at all", () => {
    const value = new Proxy(
      { note: address },
      {
        ownKeys() {
          throw new Error("unreadable");
        },
      },
    );
    expect(linkEvents.withoutDocumentAddresses(value)).toEqual({});
  });
});

describe("core click breadcrumbs inside a replay block", () => {
  afterEach(() => document.body.replaceChildren());

  // A link as PDF.js draws it into a previewed page: the page's block wrapper
  // (PdfDocumentPreview.jsx), react-pdf's page and link layer, and PDF.js's
  // link section and anchor.
  function pdfLink(attributes) {
    const wrapper = document.createElement("div");
    wrapper.className = "ph-no-capture";
    wrapper.setAttribute("data-sentry-block", "");
    let parent = wrapper;
    for (const className of [
      "react-pdf__Page",
      "react-pdf__Page__annotations annotationLayer",
    ]) {
      const layer = document.createElement("div");
      layer.className = className;
      parent.append(layer);
      parent = layer;
    }
    const section = document.createElement("section");
    section.className = "linkAnnotation";
    parent.append(section);
    const link = document.createElement("a");
    link.setAttribute("href", documentUrl);
    for (const [name, value] of Object.entries(attributes)) {
      link.setAttribute(name, value);
    }
    section.append(link);
    document.body.append(wrapper);
    return link;
  }

  it("drops a deep PDF link's title when the message stops before the block", () => {
    const link = pdfLink({ title: documentUrl });
    // The core breadcrumbs write the message as the SDK does.
    const message = htmlTreeAsString(link);
    expect(message).toBe(`a[title="${documentUrl}"]`);
    const breadcrumb = sentryOptions().beforeBreadcrumb(
      { category: "ui.click", message },
      { event: { target: link }, name: "click" },
    );
    expect(breadcrumb).toEqual({ category: "ui.click", message: "a" });
  });

  it("cuts the message at the first page layer it names", () => {
    const link = pdfLink({ "aria-label": "Report" });
    const message = htmlTreeAsString(link);
    expect(message).toContain("section.linkAnnotation > a[aria-label=");
    expect(message).not.toContain("ph-no-capture");
    // Judged on the message alone, without the live element.
    const breadcrumb = sentryOptions().beforeBreadcrumb({
      category: "ui.click",
      message,
    });
    expect(breadcrumb.message).toMatch(/(?:linkAnnotation|annotationLayer)$/);
    expect(message.startsWith(breadcrumb.message)).toBe(true);
    expect(breadcrumb.message).not.toContain("aria-label");
  });

  it("keeps a click outside any block except element titles", () => {
    const button = document.createElement("button");
    button.setAttribute("type", "button");
    button.setAttribute("title", "Download file");
    document.body.append(button);
    const message = htmlTreeAsString(button);
    const breadcrumb = { category: "ui.click", message };
    expect(message).toContain('[title="Download file"]');
    const result = sentryOptions().beforeBreadcrumb(breadcrumb, {
      event: { target: button },
    });
    expect(result.message).not.toContain("Download file");
    expect(result.message).toContain('button[type="button"]');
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
