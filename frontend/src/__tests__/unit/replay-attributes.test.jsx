import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";

import { act, render } from "src/utils/test-utils";
import { createSentryReplay } from "src/utils/sentry-replay";
import { REPLAY_BLOCK_LINKS_SELECTOR } from "src/utils/replay-block";
import SafeMarkdown from "src/utils/safe-markdown";
import CellMarkdown from "src/sections/common/CellMarkdown";
import PdfDocumentPreview from "src/components/PdfDocumentPreview";

// Synthetic sentinel: a user name and password, a path, a query value and a
// fragment; none of them may be recorded.
const { SENTINEL, pdf } = vi.hoisted(() => ({
  SENTINEL: "https://user:pass@host/p?token=t#f",
  pdf: { props: null },
}));
// (Inline styles are written as they are, so a color such as #fff is not a
// leftover; the fragment is checked together with the query.)
const LEFTOVER = /user:pass|token=|host\/p|t#f/;

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn(() => ({ name: "Replay" })),
}));
// PDF.js writes the link layer of a page itself; this stand-in writes one
// external link and one in-page link the way it does.
vi.mock("react-pdf", async () => {
  const { default: PropTypes } = await import("prop-types");
  const Document = (props) => {
    pdf.props = props;
    return <div>{props.children}</div>;
  };
  Document.propTypes = { children: PropTypes.node };
  const Page = () => (
    <div className="react-pdf__Page">
      <div className="react-pdf__Page__annotations annotationLayer">
        <a href={SENTINEL} title={SENTINEL} target="_blank" rel="noopener noreferrer">
          Report
        </a>
        <a href="#">Contents</a>
      </div>
    </div>
  );
  return { pdfjs: { GlobalWorkerOptions: {} }, Document, Page };
});

// These tests MODEL the recorder bundled in @sentry-internal/replay 9.28.1,
// as replay-block.test.jsx does (see the reasons there), with its attribute
// rule added. A blocked element is written with only its class and no
// children (build/npm/esm/index.js:1029-1035, :1173). Of the other
// elements' attributes, src, href, xlink:href, srcset, style, object data
// and table background are written as they are (made absolute, :481-497);
// every other attribute goes through the integration's maskAttributeFn,
// which with maskAllText replaces each non-space character of the
// maskAttributes names (:498-500, :9594-9622, :9722-9730). Text is masked
// with maskAllText (:565-616).
const WRITTEN_AS_IS = new Set(["src", "href", "xlink:href", "srcset", "style"]);
const writtenAsIs = (tagName, name) =>
  WRITTEN_AS_IS.has(name) ||
  (name === "background" && ["table", "td", "th"].includes(tagName)) ||
  (tagName === "object" && name === "data");
const mask = (value) => value.replace(/\S/g, "*");

function serialize(node, options) {
  if (node.nodeType === Node.TEXT_NODE) {
    const text = node.textContent;
    return { text: options.maskAllText ? mask(text) : text };
  }
  if (node.nodeType !== Node.ELEMENT_NODE) return null;
  const tagName = node.tagName.toLowerCase();
  if (node.matches(options.blockSelector)) {
    return {
      tagName,
      attributes: { class: node.getAttribute("class") ?? undefined },
      childNodes: [],
    };
  }
  const attributes = {};
  for (const { name, value } of Array.from(node.attributes)) {
    const masked =
      !writtenAsIs(tagName, name) &&
      options.maskAllText &&
      options.maskAttributes.includes(name);
    attributes[name] = masked ? mask(value) : value;
  }
  return {
    tagName,
    attributes,
    childNodes: Array.from(node.childNodes, (child) =>
      serialize(child, options),
    ).filter(Boolean),
  };
}

// The options the integration builds from createSentryReplay's: the
// configured block selectors, then the SDK defaults (:9583), then the media
// selectors when blockAllMedia is set (:9624, :9784-9786).
function recorderOptions() {
  vi.mocked(replayIntegration).mockClear();
  createSentryReplay();
  const options = vi.mocked(replayIntegration).mock.calls[0][0];
  return {
    maskAllText: options.maskAllText,
    maskAttributes: options.maskAttributes,
    blockSelector: [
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
    ].join(","),
  };
}

const recorded = (root) => JSON.stringify(serialize(root, recorderOptions()));

// A plain DOM fixture, outside React.
let fixture;
const mountHtml = (html) => {
  fixture = document.createElement("div");
  fixture.innerHTML = html;
  document.body.appendChild(fixture);
  return fixture;
};

beforeEach(() => {
  pdf.props = null;
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    },
  );
});

afterEach(() => {
  fixture?.remove();
  fixture = undefined;
  vi.unstubAllGlobals();
});

describe("URL-valued attributes in the recorded DOM", () => {
  it("records no quotation source a Markdown cell keeps", () => {
    const { container } = render(
      <CellMarkdown
        text={`<blockquote cite="${SENTINEL}">Quoted reply</blockquote>`}
      />,
    );
    // The attribute is in the DOM; only the recording leaves it out.
    expect(container.querySelector("blockquote")).toHaveAttribute(
      "cite",
      SENTINEL,
    );
    expect(recorded(container)).not.toMatch(LEFTOVER);
  });

  it("records no cite or ping value on any element", () => {
    const root = mountHtml(`
      <q cite="${SENTINEL}">quote</q>
      <ins cite="${SENTINEL}">added</ins>
      <del cite="${SENTINEL}">removed</del>
      <a href="/dashboard/develop" ping="${SENTINEL}">Develop</a>`);
    const output = recorded(root);
    expect(output).not.toMatch(LEFTOVER);
    // The app link itself is still recorded.
    expect(output).toContain('"href":"/dashboard/develop"');
  });

  it("records no link the PDF preview's link layer writes, and keeps in-page links", () => {
    const { container } = render(
      <PdfDocumentPreview
        fileUrl="blob:https://example.invalid/owned-document"
        onLoad={vi.fn()}
        onError={vi.fn()}
      />,
    );
    act(() => pdf.props.onLoadSuccess({ numPages: 1 }));
    const external = container.querySelector(`a[href="${SENTINEL}"]`);
    const internal = container.querySelector('a[href="#"]');
    expect(external).not.toBeNull();
    expect(external.matches(REPLAY_BLOCK_LINKS_SELECTOR)).toBe(true);
    expect(internal.matches(REPLAY_BLOCK_LINKS_SELECTOR)).toBe(false);
    const output = recorded(container);
    expect(output).not.toMatch(LEFTOVER);
    expect(output).toContain('"href":"#"');
  });

  it("does not copy a URL from a Markdown link title into the title attribute", () => {
    const { container } = render(
      <SafeMarkdown>
        {[
          `[open](/dashboard/develop "${SENTINEL}")`,
          '[relative](/dashboard/develop "//host/p?token=t#f")',
          '[plain](/dashboard/develop "Open the dashboard")',
        ].join(" ")}
      </SafeMarkdown>,
    );
    const [open, relative, plain] = container.querySelectorAll("a");
    // Click breadcrumbs keep an element's title.
    expect(open).not.toHaveAttribute("title");
    expect(relative).not.toHaveAttribute("title");
    expect(plain).toHaveAttribute("title", "Open the dashboard");
  });
});
