import React from "react";
import { describe, expect, it } from "vitest";

import { renderMcp } from "../../mcp/testing/renderMcp";
import { APP_LOGOS } from "../app-logos.generated";
import AppLogo from "../components/AppLogo";

// An app with no bundled logo shows initials that tell it apart from its
// neighbours in the catalog: a one-word name takes its first letter and the
// letter that opens its second syllable (Mailgun MG, Mailjet MJ), a
// CamelCase name its capitals (MailerLite ML), and the tile takes a tint
// chosen by the app's id, the same on every render.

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
    "tints Mailgun and Mailjet differently, and each the same every time (%s)",
    (mode) => {
      const colour = (app) =>
        getComputedStyle(tileOf(app, { mode })).backgroundColor;
      const mailgun = colour({ id: "custom-mailgun", name: "Mailgun" });
      const mailjet = colour({ id: "custom-mailjet", name: "Mailjet" });
      expect(mailgun).toBeTruthy();
      expect(mailjet).toBeTruthy();
      expect(mailgun).not.toBe(mailjet);
      expect(colour({ id: "custom-mailgun", name: "Mailgun" })).toBe(mailgun);
    },
  );

  it("keeps the first letters of a name of two words", () => {
    expect(tileOf({ id: "test-r2-acme", name: "Acme Docs" }).textContent).toBe(
      "AD",
    );
  });
});
