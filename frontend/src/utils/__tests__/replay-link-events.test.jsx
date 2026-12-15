import React from "react";
import { render, screen } from "@testing-library/react";
import { htmlTreeAsString } from "@sentry/core";
import { describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";
import { replayBlockProps } from "../replay-block";
import {
  FILTERED_URL_MARKER,
  notePreviewedDocument,
  scrubBlockedUiBreadcrumb,
} from "../replay-link-events";
import { createSentryReplay } from "../sentry-replay";

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn((options) => ({ name: "Replay", options })),
}));

// Each event goes through the beforeAddRecordingEvent Replay is created with.
const record = (event) => {
  createSentryReplay();
  const options = vi.mocked(replayIntegration).mock.calls.at(-1)[0];
  return options.beforeAddRecordingEvent(event);
};

// Synthetic document URL. The synthetic addresses here use parameters no
// earlier URL filter removes, so each result shows this module's filtering
// whether or not such a filter runs first. Signed addresses appear in two
// cases only: one records just what such a filter keeps, and one checks only
// that the signature is not recorded.
const documentUrl = "https://files.example.test/doc/report.docx?version=7";

const breadcrumb = (payload) => ({
  type: 5,
  timestamp: 1,
  data: { tag: "breadcrumb", payload: { timestamp: 1, ...payload } },
});

const span = (payload) => ({
  type: 5,
  timestamp: 1,
  data: {
    tag: "performanceSpan",
    payload: { startTimestamp: 1, endTimestamp: 2, ...payload },
  },
});

// A ui.click event as Replay builds it: the message written from the live
// element by htmlTreeAsString, as Replay calls it, and the given node.
const replayClick = (element, node) =>
  breadcrumb({
    type: "default",
    category: "ui.click",
    message: htmlTreeAsString(element, { maxStringLength: 200 }),
    data: { nodeId: 7, node: { id: 7, tagName: "p", ...node } },
  });

describe("Replay click breadcrumbs inside a replay block", () => {
  const renderBlock = () =>
    render(
      <div title="Share">
        <p {...replayBlockProps()} title={documentUrl}>
          <span title={documentUrl}>Report</span>
        </p>
        <button type="button" title="Copy">Copy</button>
      </div>,
    );

  it("drops the title of a blocked element from its message and node", () => {
    renderBlock();
    const blocked = screen.getByText("Report").parentElement;
    const event = replayClick(blocked, {
      textContent: "Report",
      attributes: { class: "ph-no-capture", title: documentUrl },
    });
    const { message } = event.data.payload;
    expect(message).toContain(`p.ph-no-capture[title="${documentUrl}"]`);

    const { payload } = record(event).data;
    // The parts naming elements outside the block stay as they were.
    const outside = message.slice(0, message.indexOf("p.ph-no-capture"));
    expect(outside).toContain('div[title="Share"]');
    expect(payload.message).toBe(`${outside}p.ph-no-capture`);
    expect(payload.data.node).toEqual({
      id: 7,
      tagName: "p",
      textContent: "",
      attributes: { class: "ph-no-capture" },
    });
    expect(JSON.stringify(payload)).not.toContain("files.example.test");
  });

  it("drops the elements inside the block from a click inside it", () => {
    renderBlock();
    const inner = screen.getByText("Report");
    const event = replayClick(inner, {
      tagName: "span",
      textContent: "Report",
      attributes: { title: documentUrl },
    });
    expect(event.data.payload.message).toMatch(/ > span\[title="/);

    const { payload } = record(event).data;
    expect(payload.message).toMatch(/ > p\.ph-no-capture$/);
    expect(payload.message).not.toContain('title="https');
    expect(payload.data.node.attributes).toEqual({});
    expect(payload.data.node.textContent).toBe("");
    expect(JSON.stringify(payload)).not.toContain("files.example.test");
  });

  it("keeps the breadcrumb of an element outside any block as it is", () => {
    renderBlock();
    const button = screen.getByRole("button", { name: "Copy" });
    const event = replayClick(button, {
      tagName: "button",
      textContent: "Copy",
      attributes: { title: "Copy" },
    });
    expect(event.data.payload.message).toContain('button[type="button"]');
    expect(record(event)).toEqual(event);
  });

  it("drops a deep PDF link's title when the message stops before the block", () => {
    // A link as PDF.js draws it into a previewed page: the page's block
    // wrapper (PdfDocumentPreview.jsx), react-pdf's page and link layer, and
    // PDF.js's link section and anchor, here with a long title.
    const title = `Open ${documentUrl} in a new tab`.padEnd(120, ".");
    render(
      <div {...replayBlockProps()}>
        <div className="react-pdf__Page" data-page-number="1">
          <div className="react-pdf__Page__annotations annotationLayer">
            <section className="linkAnnotation" data-annotation-id="7R">
              <a href={documentUrl} title={title}>Report</a>
            </section>
          </div>
        </div>
      </div>,
    );
    const message = htmlTreeAsString(screen.getByText("Report"), {
      maxStringLength: 200,
    });
    expect(message).toContain(title);
    expect(message).toContain("linkAnnotation");
    expect(message).not.toContain("ph-no-capture");

    // Replay records nothing inside the block, so the click has no node.
    const event = breadcrumb({
      type: "default",
      category: "ui.click",
      message,
      data: {},
    });
    const { payload } = record(event).data;
    expect(payload.message).toMatch(/(?:linkAnnotation|annotationLayer)$/);
    expect(message.startsWith(payload.message)).toBe(true);
    expect(payload.message).not.toContain("title=");
    expect(JSON.stringify(payload)).not.toContain("files.example.test");
  });
});

describe("Office viewer URL in Replay spans and breadcrumbs", () => {
  // The address PdfPreviewDrawer.jsx loads the Office viewer with.
  const viewer = `https://view.officeapps.live.com/op/embed.aspx?src=${encodeURIComponent(documentUrl)}`;
  const filtered = `https://view.officeapps.live.com/op/embed.aspx?src=${FILTERED_URL_MARKER}`;

  it("uses the existing filtered URL marker", () => {
    expect(FILTERED_URL_MARKER).toBe("[Filtered protocol URL]");
  });

  it("filters the src of the frame's resource span description", () => {
    const event = span({
      op: "resource.iframe",
      description: viewer,
      data: { size: 10, statusCode: 200 },
    });
    const { payload } = record(event).data;
    expect(payload.description).toBe(filtered);
    expect(payload.data).toEqual({ size: 10, statusCode: 200 });
  });

  it("filters the src in a span's URL fields", () => {
    const event = span({
      op: "resource.other",
      description: "https://app.invalid/dashboard",
      data: { url: viewer, "http.url": viewer, "url.full": viewer },
    });
    const { payload } = record(event).data;
    expect(payload.description).toBe("https://app.invalid/dashboard");
    expect(payload.data).toEqual({
      url: filtered,
      "http.url": filtered,
      "url.full": filtered,
    });
  });

  it("filters the src in breadcrumb URL fields, messages and arguments", () => {
    const navigation = breadcrumb({
      category: "navigation",
      data: { from: "/dashboard", to: viewer },
    });
    expect(record(navigation).data.payload.data).toEqual({
      from: "/dashboard",
      to: filtered,
    });

    const logged = `opening ${viewer} now`;
    const logLine = breadcrumb({
      category: "console",
      level: "log",
      message: logged,
      data: { logger: "console", arguments: [logged, { url: viewer }] },
    });
    const { payload } = record(logLine).data;
    expect(payload.message).toBe(`opening ${filtered} now`);
    expect(payload.data.arguments).toEqual([
      `opening ${filtered} now`,
      { url: filtered },
    ]);
  });

  it("matches the viewer URL in any letter case and keeps other URLs", () => {
    const upper = viewer.replace(
      "https://view.officeapps.live.com",
      "HTTPS://VIEW.OFFICEAPPS.LIVE.COM",
    );
    const other = `https://example.test/op/embed.aspx?src=${encodeURIComponent(documentUrl)}`;
    const event = span({
      op: "resource.other",
      description: upper,
      data: { url: other },
    });
    const { payload } = record(event).data;
    expect(payload.description).toBe(
      `HTTPS://VIEW.OFFICEAPPS.LIVE.COM/op/embed.aspx?src=${FILTERED_URL_MARKER}`,
    );
    expect(payload.data.url).toBe(other);
  });

  it("filters the src once and changes nothing on a second pass", () => {
    const once = record(span({ op: "resource.iframe", description: viewer }));
    expect(once.data.payload.description).toBe(filtered);
    expect(record(once)).toEqual(once);
  });
});

describe("previewed document addresses in Replay events", () => {
  // Synthetic address of a previewed PDF, which pdf.js fetches.
  const previewed = "https://files.example.test/doc/replay.pdf?version=r7";
  // The network span Replay records for pdf.js's fetch.
  const fetchSpan = (url) =>
    span({
      op: "resource.fetch",
      description: url,
      data: { method: "GET", statusCode: 200 },
    });

  it("filters the address while the preview is open and after it closes", () => {
    expect(record(fetchSpan(previewed))).toEqual(fetchSpan(previewed));

    const close = notePreviewedDocument(previewed);
    expect(record(fetchSpan(previewed)).data.payload.description).toBe(
      FILTERED_URL_MARKER,
    );
    close();
    expect(record(fetchSpan(previewed)).data.payload.description).toBe(
      FILTERED_URL_MARKER,
    );
  });

  it("filters the address percent-encoded once, and keeps other URLs", () => {
    const close = notePreviewedDocument(previewed);
    const logged = `loading https://viewer.example.test/?file=${encodeURIComponent(previewed)}`;
    const logLine = breadcrumb({
      category: "console",
      level: "log",
      message: logged,
      data: { logger: "console", arguments: [logged] },
    });
    const { payload } = record(logLine).data;
    close();
    const filteredLine = `loading https://viewer.example.test/?file=${FILTERED_URL_MARKER}`;
    expect(payload.message).toBe(filteredLine);
    expect(payload.data.arguments).toEqual([filteredLine]);

    const other = "https://files.example.test/doc/other.pdf?version=o7";
    expect(record(fetchSpan(other))).toEqual(fetchSpan(other));
  });

  it("filters a signed address once an earlier filter has removed its signature", () => {
    const signed =
      "https://files.example.test/doc/replay-a.pdf?Expires=1&Signature=sigval-r1";
    // What reaches this filter after a URL filter that drops signature
    // parameters and keeps the rest of the query.
    const kept = "https://files.example.test/doc/replay-a.pdf?Expires=1";
    const close = notePreviewedDocument(signed);
    expect(record(fetchSpan(kept)).data.payload.description).toBe(
      FILTERED_URL_MARKER,
    );
    const fetched = breadcrumb({
      category: "console",
      level: "log",
      message: `fetched ${kept}`,
      data: { logger: "console", arguments: [{ url: kept }] },
    });
    const { payload } = record(fetched).data;
    close();
    expect(payload.message).toBe(`fetched ${FILTERED_URL_MARKER}`);
    expect(payload.data.arguments).toEqual([{ url: FILTERED_URL_MARKER }]);
  });

  it("drops a Replay event it cannot read in full", () => {
    const close = notePreviewedDocument(previewed);
    const event = fetchSpan(previewed);
    // A field that throws when read, below the levels the earlier filters
    // copy.
    event.data.payload.data.meta = {
      note: previewed,
      get broken() {
        throw new Error("unreadable");
      },
    };
    const recorded = record(event);
    close();
    expect(recorded).toBeNull();
  });

  it("keeps a signed previewed address's signature out", () => {
    const signature = "sigval-replay-9";
    const signed = `https://files.example.test/doc/signed.pdf?X-Amz-Signature=${signature}&version=s9`;
    const close = notePreviewedDocument(signed);
    const recorded = record(fetchSpan(signed));
    close();
    expect(JSON.stringify(recorded)).not.toContain(signature);
  });
});

describe("scrubBlockedUiBreadcrumb attribute-only block", () => {
  it("scrubs UI breadcrumbs inside elements marked only with data-sentry-block", () => {
    const host = document.createElement("div");
    host.setAttribute("data-sentry-block", "");
    const btn = document.createElement("button");
    host.appendChild(btn);
    const result = scrubBlockedUiBreadcrumb(
      { category: "ui.click", message: "div > button.doc-link" },
      { event: { target: btn } },
    );
    expect(result.message).toBe("div");
  });

  it("drops title attributes carrying user text from non-SafeLink click breadcrumbs", () => {
    const sentinel = "SENTINEL_USER_PROJECT_TITLE_991";
    const outerSentinel = "OUTER_USER_NOTE_442";
    render(
      <div title={outerSentinel}>
        <button type="button" data-testid="doc-action" title={sentinel}>
          Open
        </button>
      </div>,
    );
    const button = screen.getByTestId("doc-action");
    const rawMessage = htmlTreeAsString(button, { maxStringLength: 80 });
    expect(rawMessage).toContain(sentinel);

    const result = scrubBlockedUiBreadcrumb(
      { category: "ui.click", message: rawMessage },
      { event: { target: button } },
    );
    expect(result.message).not.toContain(sentinel);
    expect(result.message).not.toContain(outerSentinel);
    expect(result.message).not.toContain("title=");
    expect(result.message).toContain('button[type="button"]');
  });

  it("strips truncated and quoted title attributes in UI breadcrumbs", () => {
    const truncated =
      'div[title="User "quoted" note"] > span[title="TRUNCATED_USER_TEXT_773';
    const result = scrubBlockedUiBreadcrumb({
      category: "ui.click",
      message: truncated,
    });
    expect(result.message).toBe("div > span");
    expect(result.message).not.toContain("TRUNCATED_USER_TEXT_773");
    expect(result.message).not.toContain("quoted");
  });
});
