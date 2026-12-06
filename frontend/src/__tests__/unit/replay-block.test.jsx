import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";

import { render } from "src/utils/test-utils";
import { createSentryReplay } from "src/utils/sentry-replay";
import InviteLinksResult from "src/pages/dashboard/settings/UserManagementV2/invite-links/InviteLinksResult";
import { InviteLinkCell } from "src/pages/dashboard/settings/UserManagementV2/invite-links/InviteLinkCells";
import SafeMarkdown from "src/utils/safe-markdown";
import SkillMarkdownPreview from "src/sections/skills/components/SkillMarkdownPreview";

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn(() => ({ name: "Replay" })),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

// These tests MODEL rrweb's blocked-element rule; they do not run rrweb.
// The recorder bundled in @sentry-internal/replay 9.28.1 is internal to that
// package: its only exports are replayIntegration and getReplay
// (build/npm/esm/index.js:9994, build/npm/cjs/index.js:9996-9997; the
// package "exports" map allows no deep import), and recording starts from
// afterAllSetup behind the SDK's browser check (esm :9810). The tests
// serialize the real rendered DOM with the recorder's rule for blocked
// elements, copied from that build: a blocked element is written with only
// its class and size (rr_width, rr_height; esm :1029-1035) and its children
// are not written (:1173); an element added later is handled the same way
// (:2297-2304).
// Every other element keeps all its attributes, as written, and its
// children; form fields keep their value (Replay masks values, kept here so
// the check is strict).
function serialize(node, blockSelector) {
  if (node.nodeType === Node.TEXT_NODE) return { text: node.textContent };
  if (node.nodeType !== Node.ELEMENT_NODE) return null;
  const tagName = node.tagName.toLowerCase();
  if (node.matches(blockSelector)) {
    return {
      tagName,
      attributes: {
        class: node.getAttribute("class") ?? undefined,
        rr_width: "0px",
        rr_height: "0px",
      },
      childNodes: [],
    };
  }
  const attributes = Object.fromEntries(
    Array.from(node.attributes, (attribute) => [
      attribute.name,
      attribute.value,
    ]),
  );
  if (typeof node.value === "string") attributes.value = node.value;
  return {
    tagName,
    attributes,
    childNodes: Array.from(node.childNodes, (child) =>
      serialize(child, blockSelector),
    ).filter(Boolean),
  };
}

// The block selector the integration builds from createSentryReplay's
// options: the configured selectors, then the SDK defaults (:9583), then the
// media selectors when blockAllMedia is set (:9624, :9784-9786).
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

// Synthetic credential link values.
const inviteToken = "c8x-inv5f2a1b3c";
const shareToken = "c8x-shr9d8e7f6a";
const inviteLink = `https://app.invalid/auth/jwt/invitation/accept/TVRJek5EVTI/${inviteToken}`;
const shareLink = `https://app.invalid/shared/${shareToken}`;

const recorded = (root = document.body) =>
  JSON.stringify(serialize(root, recorderBlockSelector()));

// A plain DOM fixture, outside React.
let fixture;
const mountHtml = (html) => {
  fixture = document.createElement("div");
  fixture.innerHTML = html;
  document.body.appendChild(fixture);
  return fixture;
};

afterEach(() => {
  fixture?.remove();
  fixture = undefined;
});

describe("credential links in the recorded DOM", () => {
  it("records no attribute of a link inside a blocked element, for every element that can carry one", () => {
    const root = mountHtml(`
      <main>
        <a id="ordinary" href="https://app.invalid/dashboard/develop">Develop</a>
        <div data-sentry-block>
          <a href="${shareLink}" title="${shareLink}">${shareLink}</a>
          <picture>
            <source srcset="${shareLink} 1x" />
            <img src="${shareLink}" srcset="${shareLink} 2x" alt="" />
          </picture>
          <iframe src="${shareLink}"></iframe>
          <script type="application/json" src="${shareLink}"></script>
          <form action="${shareLink}">
            <button formaction="${shareLink}">Open</button>
            <input value="${shareLink}" />
          </form>
          <svg><use href="${shareLink}#a" xlink:href="${shareLink}#b"></use></svg>
          <span style="background-image: url('${shareLink}')">Link</span>
        </div>
      </main>`);
    // The link is in the DOM, and the serialization keeps ordinary links.
    expect(root.innerHTML).toContain(shareToken);
    const output = recorded(root);
    expect(output).toContain("https://app.invalid/dashboard/develop");
    expect(output).not.toContain(shareToken);
  });

  it("records the same link outside a blocked element (control)", () => {
    const root = mountHtml(
      `<a href="${shareLink}">Open</a><span style="background-image: url('${shareLink}')"></span>`,
    );
    const output = recorded(root);
    expect(output).toContain(`"href":"${shareLink}"`);
    expect(output).toContain(shareToken);
  });

  it("records no credential or external link from rendered Markdown, and keeps same-origin app links", () => {
    const imageToken = "c8x-img7a6b5c4d";
    const docsPage = "c8x-docs3f2e1d0c";
    const content = [
      `[share](${shareLink})`,
      `[invite](${inviteLink})`,
      `![image](https://app.invalid/shared/${imageToken})`,
      `[docs](https://docs.example/${docsPage})`,
      "[develop](/dashboard/develop)",
    ].join(" ");
    render(
      <>
        <SafeMarkdown>{content}</SafeMarkdown>
        <SkillMarkdownPreview content={content} />
      </>,
    );
    const html = document.body.innerHTML;
    for (const value of [shareToken, inviteToken, imageToken, docsPage]) {
      expect(html).toContain(value);
    }
    const output = recorded();
    for (const value of [shareToken, inviteToken, imageToken, docsPage]) {
      expect(output).not.toContain(value);
    }
    expect(output).toContain('"href":"/dashboard/develop"');
  });

  it("records no same-origin Markdown link whose query holds search text or an encoded signed URL", () => {
    // Synthetic search text and signature.
    const signed = "https://files.example/p?sig=c0ffee-rb5g";
    const content = [
      "[skills](/dashboard/skills?search=quarterly-rb5g)",
      `[file](/dashboard?file=${encodeURIComponent(signed)})`,
      "[develop](/dashboard/develop)",
    ].join(" ");
    render(<SafeMarkdown>{content}</SafeMarkdown>);
    const html = document.body.innerHTML;
    expect(html).toContain("quarterly-rb5g");
    expect(html).toContain("c0ffee-rb5g");
    const output = recorded();
    expect(output).not.toContain("quarterly-rb5g");
    expect(output).not.toContain("c0ffee-rb5g");
    expect(output).toContain('"href":"/dashboard/develop"');
  });

  it("records no invite link from the invite result dialog or the members grid", () => {
    render(
      <>
        <InviteLinksResult
          open
          invites={[{ email: "one@example.com", inviteLink }]}
          onClose={vi.fn()}
          onInviteMore={vi.fn()}
        />
        <InviteLinkCell data={{ invite_link: inviteLink }} />
      </>,
    );
    expect(document.body.innerHTML).toContain(inviteToken);
    const output = recorded();
    expect(output).not.toContain(inviteToken);
    expect(output).toContain("one@example.com");
  });
});
