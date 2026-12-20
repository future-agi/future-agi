import React from "react";
import { describe, expect, it } from "vitest";

import { renderMcp } from "../../mcp/testing/renderMcp";
import { LogoMark } from "../../components/frame";
import { APP_LOGOS } from "../app-logos.generated";
import AppLogo from "../components/AppLogo";

// An app with no bundled logo shows initials that tell it apart from its
// neighbours in the catalog: a one-word name takes its first letter and the
// letter that opens its second syllable (Mailgun MG, Mailjet MJ), a
// CamelCase name its capitals (MailerLite ML). The tile itself is the plain
// neutral LogoMark tile (no per-app or per-category tint), the same on every
// render, so the initials alone tell the apps apart.

const tileOf = (app, options) => {
  const { container } = renderMcp(<AppLogo app={app} />, options);
  expect(container.querySelector("img")).toBeNull();
  return container.querySelector("[aria-hidden]");
};

const APPS = [
  [{ id: "custom-mailgun", name: "Mailgun" }, "MG"],
  [{ id: "custom-mailjet", name: "Mailjet" }, "MJ"],
  [{ id: "custom-mailerlite", name: "MailerLite" }, "ML"],
  [{ id: "custom-mapbox", name: "Mapbox" }, "MB"],
  [{ id: "custom-activecampaign", name: "ActiveCampaign" }, "AC"],
  [{ id: "custom-shopify", name: "Shopify" }, "SP"],
];

const DEV_FALLBACK_REGRESSION_CASES = [
  // Vowel-initial single words: origin/dev starts scanning at index 1 so the
  // leading vowel is not treated as the first vowel run (Abacum -> AC, not AB).
  [{ id: "abacum", name: "Abacum" }, "AC"],
  [{ id: "custom-asana-fallback", name: "Asana" }, "AN"],
  [{ id: "custom-uber-fallback", name: "Uber" }, "UR"],
  [{ id: "custom-odoo-fallback", name: "Odoo" }, "OD"],
  // Single-word consonant clusters, vowelless, single-letter, and empty names.
  [{ id: "custom-post", name: "Post" }, "PS"],
  [{ id: "custom-crm", name: "Crm" }, "CR"],
  [{ id: "custom-single-char", name: "X" }, "X"],
  [{ id: "custom-empty", name: "" }, "?"],
  [{ id: "custom-punct", name: "---" }, "?"],
  // Multi-word, separator-delimited, and CamelCase / digit-boundary names.
  [{ id: "custom-two-words", name: "Acme Docs" }, "AD"],
  [{ id: "custom-hyphenated", name: "Alpha-Beta" }, "AB"],
  [{ id: "custom-underscored", name: "Foo_Bar Baz" }, "FB"],
  [{ id: "custom-digit-camel", name: "1Password" }, "1P"],
  [{ id: "custom-mid-digit-camel", name: "my2App" }, "MA"],
];

describe("initials for an app with no bundled logo", () => {
  it("has no bundled logo for the apps it names", () => {
    for (const [app] of APPS) expect(APP_LOGOS[app.id], app.id).toBeUndefined();
  });

  it.each(APPS)("shows %o as %s", (app, initials) => {
    expect(tileOf(app).textContent).toBe(initials);
  });

  it("gives every one of these apps different initials", () => {
    const seen = APPS.map(([app]) => tileOf(app).textContent);
    expect(new Set(seen).size).toBe(APPS.length);
  });

  it.each(["light", "dark"])(
    "puts Mailgun and Mailjet on the neutral tile, told apart by initials, the same every time (%s)",
    (mode) => {
      const MAILGUN = { id: "custom-mailgun", name: "Mailgun" };
      const MAILJET = { id: "custom-mailjet", name: "Mailjet" };
      const colour = (app) =>
        getComputedStyle(tileOf(app, { mode })).backgroundColor;
      const { container } = renderMcp(
        <LogoMark name="Plain" initials="PL" size={32} framed />,
        { mode },
      );
      const neutral = getComputedStyle(
        container.querySelector("[aria-hidden]"),
      ).backgroundColor;
      const mailgun = colour(MAILGUN);
      const mailjet = colour(MAILJET);
      expect(neutral).toBeTruthy();
      expect(mailgun).toBe(neutral);
      expect(mailjet).toBe(neutral);
      expect(tileOf(MAILGUN, { mode }).textContent).not.toBe(
        tileOf(MAILJET, { mode }).textContent,
      );
      expect(colour(MAILGUN)).toBe(mailgun);
    },
  );

  it("keeps the first letters of a name of two words", () => {
    expect(tileOf({ id: "test-r2-acme", name: "Acme Docs" }).textContent).toBe(
      "AD",
    );
  });

  it("matches origin/dev fallback initials for Abacum and single/multi-word edge cases", () => {
    expect(APP_LOGOS.abacum).toBeUndefined();
    for (const [app, expected] of DEV_FALLBACK_REGRESSION_CASES) {
      expect(APP_LOGOS[app.id], app.id).toBeUndefined();
      expect(tileOf(app).textContent, `${app.id} (${app.name})`).toBe(expected);
    }
  });
});
