import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";

import { render } from "src/utils/test-utils";
import { createSentryReplay } from "src/utils/sentry-replay";
import SafeMarkdown from "src/utils/safe-markdown";
import SkillMarkdownPreview from "src/sections/skills/components/SkillMarkdownPreview";
import { ExternalPipeline } from "src/sections/skills/review/ReleaseReviewBody";
import LinkifiedTypography from "src/components/LinkifiedTypography/LinkifiedTypography";
import ImageBlot from "src/components/PromptCards/Blots/ImageBlot";
import { needsReplayBlock } from "src/utils/replay-block";
import {
  samlUrlPrivacyIntegration,
  scrubSamlBreadcrumb,
  scrubSamlRecordingEvent,
  scrubSamlSpan,
  scrubSamlTelemetryEvent,
  setTelemetryOwnOrigins,
} from "src/utils/saml-telemetry-urls";

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn(() => ({ name: "Replay" })),
}));

// Every URL shape below on every surface that can carry it to Sentry: the
// telemetry fields (spans, breadcrumbs of each kind, resource timing in
// tracing and Replay, the event request URL and Referer, Replay page URLs,
// pageload attributes) and the recorded DOM of each renderer of content the
// app did not write. Each shape carries its own synthetic secret, so a
// failure names the shape and the surface.

// The page is on jsdom's origin; the API host is another origin, as in
// production (main.jsx passes HOST_API).
const page = window.location.origin;
const api = "https://api.owned.invalid";
setTelemetryOwnOrigins({ api });

const SHAPES = [
  {
    name: "S3 query signature (SigV4)",
    url: "https://bucket-a.s3.amazonaws.com/uploads/cat.png?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=AKIDEXAMPLE%2F20261206%2Fus-east-1%2Fs3%2Faws4_request&X-Amz-Date=20261206T000000Z&X-Amz-Expires=900&X-Amz-SignedHeaders=host&X-Amz-Signature=s3v4sig5d2f0c9a",
    secret: "s3v4sig5d2f0c9a",
  },
  {
    name: "S3 query signature (SigV2)",
    url: "https://bucket-a.s3.amazonaws.com/uploads/cat.png?AWSAccessKeyId=AKIDEXAMPLE&Expires=1765000000&Signature=s3v2sig7b31e8f4",
    secret: "s3v2sig7b31e8f4",
  },
  {
    name: "GCS V2 signature",
    url: "https://storage.googleapis.com/bucket-b/cat.png?GoogleAccessId=reader%40project.iam.gserviceaccount.com&Expires=1765000000&Signature=gcsv2sig0d2f6e83",
    secret: "gcsv2sig0d2f6e83",
  },
  {
    name: "GCS V4 signature",
    url: "https://storage.googleapis.com/bucket-b/cat.png?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Credential=reader%2F20261206&X-Goog-Signature=gcsv4sig9e4b7a1c",
    secret: "gcsv4sig9e4b7a1c",
  },
  {
    name: "Azure SAS",
    url: "https://account.blob.core.windows.net/media/cat.png?sv=2022-11-02&se=2026-12-07T00%3A00%3A00Z&sp=r&sig=sassigc0ffee5a",
    secret: "sassigc0ffee5a",
  },
  {
    name: "CloudFront signature",
    url: "https://d111111abcdef8.cloudfront.net/media/cat.png?Expires=1765000000&Signature=cfsig3b9d1e77&Key-Pair-Id=K2JCJMDEHXQW5F",
    secret: "cfsig3b9d1e77",
  },
  {
    name: "CDN token in the path",
    url: "https://customer-a1b2.cloudflarestream.com/cdnpathtok8f3a2c6d/thumbnails/thumbnail.jpg",
    secret: "cdnpathtok8f3a2c6d",
  },
  {
    name: "user name and password",
    url: "https://reader:userinfopw4e6a9b@files.example.test/report.csv",
    secret: "userinfopw4e6a9b",
  },
  {
    name: "protocol-relative link",
    url: "//cdn.example.test/media/cat.png?token=protorel2a7c5e1f",
    secret: "protorel2a7c5e1f",
  },
  {
    name: "relative link to the shared page through a dot segment",
    url: "/docs/../shared/relshare6d1f3b8a",
    secret: "relshare6d1f3b8a",
  },
  {
    name: "relative link resolved against a <base href> on another origin",
    url: "report.csv?sig=basesig1c4e7a9d",
    base: "https://files.example.test/drop/",
    secret: "basesig1c4e7a9d",
  },
  {
    name: "app shared-link page",
    url: `${page}/shared/appshare3e8b0d2c`,
    secret: "appshare3e8b0d2c",
  },
  {
    name: "app invitation page",
    url: `${page}/auth/jwt/invitation/accept/TVRJek5EVTI/appinvite9a5c1e7f`,
    secret: "appinvite9a5c1e7f",
  },
  // Hosts that only look like the API host: origins are compared exactly.
  {
    name: "lookalike host with the API host as a prefix",
    url: "https://api.owned.invalid.evil.example/api/logs/apilook3c9e1b7d?page=2",
    secret: "apilook3c9e1b7d",
  },
  {
    name: "lookalike host with a hyphen",
    url: "https://api-owned.invalid/api/logs/?page=2&key=apihyph8d2f4a6c",
    secret: "apihyph8d2f4a6c",
  },
  {
    name: "storage subdomain of the API host",
    url: "https://files.api.owned.invalid/u/cat.png?sig=apisub5e7a9c1b",
    secret: "apisub5e7a9c1b",
  },
  {
    name: "API host on another port",
    url: "https://api.owned.invalid:8443/api/logs/apiport6b1d3f8e",
    secret: "apiport6b1d3f8e",
  },
  {
    name: "API request with a query name outside the allowlist",
    url: `${api}/model-hub/develops/?page=2&upload_token=apiquery2c4e6a8b`,
    secret: "apiquery2c4e6a8b",
  },
  {
    name: "API request with free text in the query",
    url: `${api}/model-hub/develops/?page=2&search=jane.apitext7f3b@example.invalid`,
    secret: "jane.apitext7f3b",
  },
  {
    name: "signed storage URL on a subdomain of the app domain",
    url: "https://files.owned.invalid/uploads/cat.png?X-Amz-Signature=appsub9c2e4f6a&sig=appsub9c2e4f6a",
    secret: "appsub9c2e4f6a",
  },
  // Request URLs as an application passed them, not normalized by the
  // browser: telemetry URL fields only (see the card for free text).
  {
    name: "request URL with a space in the path",
    url: "https://cdn.example.test/my file.png?sig=spacesig4b2d6f8a",
    secret: "spacesig4b2d6f8a",
    raw: true,
  },
  {
    name: "request URL with leading whitespace",
    url: "  https://account.blob.core.windows.net/x.png?sig=leadsig7e3c1a5b",
    secret: "leadsig7e3c1a5b",
    raw: true,
  },
];

// The URL the browser opens or loads: resolved against the document base.
const resolve = (url, base = page) => new URL(url, base).href;

// Telemetry surfaces, each given the resolved URL as the SDK records it.
// Shapes of @sentry/browser and @sentry-internal/replay 9.28.1 events;
// values synthetic. IN_TEXT marks the surfaces that carry the URL inside
// text (a selector, a console message), where a URL ends at whitespace.
const IN_TEXT = true;
const TELEMETRY_SURFACES = [
  [
    "tracing resource span (named without the page origin)",
    (url) =>
      scrubSamlTelemetryEvent({
        type: "transaction",
        spans: [{ op: "resource.img", description: url.replace(page, "") }],
      }),
  ],
  [
    "http.client span (description, http.url, url.full, query attributes)",
    (url) => {
      const parsed = new URL(url);
      const data = {
        url,
        type: "fetch",
        "http.method": "GET",
        "http.url": url,
        "url.full": url,
        "http.query": parsed.search,
        "url.query": parsed.search,
        "http.fragment": parsed.hash,
        "server.address": parsed.host,
      };
      return [
        scrubSamlSpan({ op: "http.client", description: `GET ${url}`, data }),
        // A standalone span names its operation in sentry.op.
        scrubSamlSpan({
          description: `GET ${url}`,
          attributes: { ...data, "sentry.op": "http.client" },
        }),
      ];
    },
  ],
  [
    "fetch breadcrumb",
    (url) =>
      scrubSamlBreadcrumb({
        type: "http",
        category: "fetch",
        data: { method: "GET", url, status_code: 200 },
      }),
  ],
  [
    "xhr breadcrumb",
    (url) =>
      scrubSamlBreadcrumb({
        type: "http",
        category: "xhr",
        data: { method: "GET", url, status_code: 200 },
      }),
  ],
  [
    "navigation breadcrumb",
    (url) =>
      scrubSamlBreadcrumb({
        category: "navigation",
        data: { from: "/dashboard", to: url },
      }),
  ],
  [
    "click breadcrumb (element title in the selector)",
    (url) =>
      scrubSamlBreadcrumb({
        category: "ui.click",
        message: `body > div > a.link[title="${url}"]`,
      }),
    IN_TEXT,
  ],
  [
    "console breadcrumb",
    (url) =>
      scrubSamlBreadcrumb({
        category: "console",
        message: `Loaded ${url}`,
        data: { arguments: ["Loaded", url], logger: "console" },
      }),
    IN_TEXT,
  ],
  [
    "Replay resource timing",
    (url) =>
      scrubSamlRecordingEvent({
        type: 5,
        timestamp: 1,
        data: {
          tag: "performanceSpan",
          payload: { op: "resource.img", description: url },
        },
      }),
  ],
  [
    "Replay network request",
    (url) =>
      scrubSamlRecordingEvent({
        type: 5,
        timestamp: 1,
        data: {
          tag: "performanceSpan",
          payload: {
            op: "resource.fetch",
            description: url,
            data: { method: "GET", statusCode: 200 },
          },
        },
      }),
  ],
  [
    "Replay click and navigation breadcrumbs",
    (url) =>
      ["ui.click", "navigation"].map((category) =>
        scrubSamlRecordingEvent({
          type: 5,
          timestamp: 1,
          data: {
            tag: "breadcrumb",
            payload: {
              category,
              message: `a[title="${url}"]`,
              data: {
                to: url,
                node: { id: 1, tagName: "a", attributes: { title: url } },
              },
            },
          },
        }),
      ),
    IN_TEXT,
  ],
  [
    "event request URL and Referer",
    (url) =>
      scrubSamlTelemetryEvent({
        request: { url, headers: { Referer: url } },
      }),
  ],
  [
    "Replay page URLs (replay event, Meta)",
    (url) => [
      samlUrlPrivacyIntegration().processEvent({
        type: "replay_event",
        request: { url },
        urls: [url],
      }),
      scrubSamlRecordingEvent({ type: 4, data: { href: url } }),
    ],
  ],
  [
    "pageload LCP URL",
    (url) =>
      scrubSamlTelemetryEvent({
        type: "transaction",
        contexts: { trace: { op: "pageload", data: { "lcp.url": url } } },
      }),
  ],
  [
    "pageload LCP element and layout-shift source (selectors)",
    (url) =>
      scrubSamlTelemetryEvent({
        type: "transaction",
        contexts: {
          trace: {
            op: "pageload",
            data: {
              "lcp.element": `body > img[alt="${url}"]`,
              "cls.source.1": `div > a[title="${url}"]`,
            },
          },
        },
      }),
    IN_TEXT,
  ],
];

// These tests MODEL rrweb's blocked-element rule, as replay-block.test.jsx
// does (see the reasons there): a blocked element is written with only its
// class and size and without children; every other element keeps all its
// attributes as written, and its text.
function serialize(node, blockSelector) {
  if (node.nodeType === Node.TEXT_NODE) return { text: node.textContent };
  if (node.nodeType !== Node.ELEMENT_NODE) return null;
  const tagName = node.tagName.toLowerCase();
  if (node.matches(blockSelector)) {
    return {
      tagName,
      attributes: { class: node.getAttribute("class") ?? undefined },
      childNodes: [],
    };
  }
  return {
    tagName,
    attributes: Object.fromEntries(
      Array.from(node.attributes, (attribute) => [
        attribute.name,
        attribute.value,
      ]),
    ),
    childNodes: Array.from(node.childNodes, (child) =>
      serialize(child, blockSelector),
    ).filter(Boolean),
  };
}

function recorderBlockSelector() {
  vi.mocked(replayIntegration).mockClear();
  createSentryReplay();
  const options = vi.mocked(replayIntegration).mock.calls[0][0];
  return [
    ...options.block,
    ".sentry-block",
    "[data-sentry-block]",
    "base",
    "iframe[srcdoc]:not([src])",
    ...(options.blockAllMedia
      ? [
          'img,image,svg,video,object,picture,embed,map,audio,link[rel="icon"],link[rel="apple-touch-icon"]',
        ]
      : []),
  ].join(",");
}

// Renderers, each given the URL as written in the content. A renderer that
// does not turn a value into a link or media element (a relative link in a
// skill file, a plain-text URL) is still checked.
const isAbsoluteWeb = (url) => /^https?:\/\//i.test(url);
const DOM_SURFACES = [
  [
    "Markdown link",
    (url) => <SafeMarkdown>{`[open](${url})`}</SafeMarkdown>,
    () => true,
  ],
  [
    "Markdown image (link fallback, or image)",
    (url) => <SafeMarkdown>{`![picture](${url})`}</SafeMarkdown>,
    () => true,
  ],
  [
    "skill file link",
    (url) => <SkillMarkdownPreview content={`[open](${url})`} />,
    () => true,
  ],
  [
    "release review pipeline link",
    (url) => (
      <ExternalPipeline
        reference={{
          url,
          configurationIdentity: "pipeline-config",
          decision: "approved",
          recordedBy: "operator",
        }}
      />
    ),
    () => true,
  ],
  [
    "linked text",
    (url) => <LinkifiedTypography text={`See ${url} now`} />,
    // Text without a link stays text (masked by Replay's text masking).
    isAbsoluteWeb,
  ],
];

// The prompt editor's media block, created as Quill creates it.
const mediaEmbed = (url) =>
  ImageBlot.create({ url, name: "cat.png", size: 1, id: "img-1" });

let base;
afterEach(() => {
  base?.remove();
  base = undefined;
});

describe("every URL shape on every telemetry and recorded-DOM surface", () => {
  it.each(SHAPES)(
    "$name: no telemetry surface keeps the secret",
    ({ url, base: baseHref, secret, raw }) => {
      const value = raw ? url : resolve(url, baseHref);
      for (const [surface, send, inText] of TELEMETRY_SURFACES) {
        if (raw && inText) continue;
        expect(JSON.stringify(send(value)), surface).not.toContain(secret);
      }
    },
  );

  it.each(SHAPES.filter(({ raw }) => !raw))(
    "$name: no renderer records the secret",
    ({ url, base: baseHref, secret }) => {
      if (baseHref) {
        base = document.createElement("base");
        base.setAttribute("href", baseHref);
        document.head.appendChild(base);
      }
      const selector = recorderBlockSelector();
      for (const [surface, element, applies] of DOM_SURFACES) {
        if (!applies(url)) continue;
        const { container, unmount } = render(element(url));
        expect(
          JSON.stringify(serialize(container, selector)),
          surface,
        ).not.toContain(secret);
        unmount();
      }
      // The media block keeps the URL in its data attribute (the editor
      // reads it back); the recording must not keep it.
      const node = mediaEmbed(url);
      expect(node.outerHTML).toContain(secret);
      expect(
        JSON.stringify(serialize(node, selector)),
        "prompt media block",
      ).not.toContain(secret);
    },
  );

  it.each(
    // Every shape on neither the page origin nor exactly the API origin,
    // lookalike hosts included.
    SHAPES.filter(({ url, base: baseHref }) => {
      const { origin } = new URL(url, baseHref ?? page);
      return origin !== page && origin !== api;
    }),
  )(
    "$name: a URL on another origin keeps only its origin",
    ({ url, base: baseHref }) => {
      const resolved = resolve(url, baseHref);
      const { origin } = new URL(resolved);
      const span = scrubSamlSpan({
        op: "http.client",
        description: `GET ${resolved}`,
        data: { "http.url": resolved, "http.query": new URL(resolved).search },
      });
      expect(span.description).toBe(`GET ${origin}`);
      expect(span.data).toEqual({ "http.url": origin, "http.query": "" });
      const replay = scrubSamlRecordingEvent({
        type: 5,
        data: {
          tag: "performanceSpan",
          payload: { op: "resource.img", description: resolved },
        },
      });
      expect(replay.data.payload.description).toBe(origin);
      expect(
        scrubSamlBreadcrumb({ category: "xhr", data: { url: resolved } }).data
          .url,
      ).toBe(origin);
      // Links and media to it are not recorded (the <base> case is covered
      // with the document base in place, above).
      if (!baseHref) expect(needsReplayBlock(url)).toBe(true);
    },
  );

  it("a same-origin resource loses its query and fragment in tracing and Replay", () => {
    const secret = "sameorig5b8d2e4a";
    const asset = `${page}/media/cat.png?token=${secret}#frame`;
    const spans = scrubSamlTelemetryEvent({
      type: "transaction",
      spans: [{ op: "resource.img", description: asset.replace(page, "") }],
    }).spans;
    expect(spans[0].description).toBe("/media/cat.png");
    const replay = scrubSamlRecordingEvent({
      type: 5,
      data: {
        tag: "performanceSpan",
        payload: { op: "resource.img", description: asset },
      },
    });
    expect(replay.data.payload.description).toBe(`${page}/media/cat.png`);
  });

  it("an ordinary app link, page and API request keep their path and query", () => {
    const appPath = "/dashboard/develop?tab=2";
    const appUrl = `${page}${appPath}`;
    const apiUrl = `${api}/model-hub/develops/?page=2`;
    expect(
      scrubSamlBreadcrumb({
        category: "navigation",
        data: { from: "/dashboard", to: appPath },
      }).data.to,
    ).toBe(appPath);
    expect(
      scrubSamlTelemetryEvent({ request: { url: appUrl } }).request.url,
    ).toBe(appUrl);
    for (const url of [appUrl, apiUrl]) {
      const data = { url, "http.url": url, "http.query": new URL(url).search };
      expect(
        scrubSamlSpan({ op: "http.client", description: `GET ${url}`, data }),
      ).toEqual({ op: "http.client", description: `GET ${url}`, data });
      expect(
        scrubSamlBreadcrumb({ category: "fetch", data: { url } }).data.url,
      ).toBe(url);
    }
    // The rendered app link is recorded as usual.
    const selector = recorderBlockSelector();
    const { container } = render(
      <SafeMarkdown>{`[develop](${appPath})`}</SafeMarkdown>,
    );
    expect(container.querySelector("a")).not.toHaveAttribute(
      "data-sentry-block",
    );
    expect(JSON.stringify(serialize(container, selector))).toContain(appPath);
  });

  it("an API URL keeps its scrubbed path and only allowlisted query names; lookalike hosts and signed storage keep only their origin", () => {
    // The API path keeps the page-scoped scrub (the MCP request id) and
    // drops a query name outside API_QUERY_KEYS.
    const apiCall = `${api}/api/mcp/oauth/approve-info/?request_id=mcp-req-77a1&page=2&upload_token=tok-3e9f`;
    const apiKept = `${api}/api/mcp/oauth/approve-info/?page=2`;
    expect(
      scrubSamlBreadcrumb({ category: "fetch", data: { url: apiCall } }).data
        .url,
    ).toBe(apiKept);
    expect(
      scrubSamlSpan({ op: "http.client", description: `GET ${apiCall}` })
        .description,
    ).toBe(`GET ${apiKept}`);
    for (const [url, origin] of [
      [
        "https://api.owned.invalid.evil.example/api/logs/?page=2",
        "https://api.owned.invalid.evil.example",
      ],
      ["https://api-owned.invalid/api/logs/?page=2", "https://api-owned.invalid"],
      ["http://api.owned.invalid/api/logs/?page=2", "http://api.owned.invalid"],
      [
        "https://bucket-a.s3.amazonaws.com/u/cat.png?X-Amz-Signature=s3-5d2f",
        "https://bucket-a.s3.amazonaws.com",
      ],
    ]) {
      expect(
        scrubSamlBreadcrumb({ category: "fetch", data: { url } }).data.url,
      ).toBe(origin);
    }
  });

  it("an ordinary external docs link is blocked and reduced like any other external URL", () => {
    const docs = "https://docs.example.test/guide?page=2";
    const { container } = render(
      <SafeMarkdown>{`[guide](${docs})`}</SafeMarkdown>,
    );
    const link = container.querySelector("a");
    expect(link).toHaveAttribute("data-sentry-block");
    expect(link).toHaveAttribute("href", docs);
    expect(
      scrubSamlBreadcrumb({ category: "xhr", data: { url: docs } }).data.url,
    ).toBe("https://docs.example.test");
  });

  it("links keep working: rendered without a user name or password", () => {
    const { container } = render(
      <SafeMarkdown>
        {"[report](https://reader:userinfopw4e6a9b@files.example.test/report.csv)"}
      </SafeMarkdown>,
    );
    const link = container.querySelector("a");
    expect(link).toHaveAttribute(
      "href",
      "https://files.example.test/report.csv",
    );
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("data-sentry-block");
  });
});
