import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";
import { JSDOM } from "jsdom";
import { describe, expect, it } from "vitest";

// A remote @import inside the head stylesheet holds first paint until a new
// connection to Google and two more CSS responses finish. Inter is self-hosted
// (main.jsx); IBM Plex Sans loads from a link that does not block rendering.
const globalCss = readFileSync(resolve(cwd(), "src/global.css"), "utf8");
const indexHtml = readFileSync(resolve(cwd(), "index.html"), "utf8");

const GLOBAL_STYLESHEET = '<link rel="stylesheet" href="/src/global.css" />';
const IBM_PLEX_SANS =
  "https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:ital,wght@0,100;0,200;0,300;0,400;0,500;0,600;0,700;1,100;1,200;1,300;1,400;1,500;1,600;1,700&display=swap";
const GOOGLE_HOST = /google|gstatic/;

const head = () => new JSDOM(indexHtml).window.document;

const googleFontLinks = () => [
  ...head().querySelectorAll('link[href*="fonts.googleapis.com"]'),
];

describe("fonts on the first paint", () => {
  it("global.css imports no remote stylesheet", () => {
    expect(globalCss).not.toMatch(/@import\s+url\(\s*["']?https?:/);
    expect(globalCss).not.toContain("fonts.googleapis.com");
    expect(globalCss).toContain(
      '@import "simplebar-react/dist/simplebar.min.css";',
    );
  });

  it("index.html loads IBM Plex Sans without blocking rendering", () => {
    const links = googleFontLinks();
    expect(links).toHaveLength(1);
    const [link] = links;
    expect(link.getAttribute("rel")).toBe("stylesheet");
    expect(link.getAttribute("media")).toBe("print");
    expect(link.getAttribute("onload")).toMatch(
      /^this\.media\s*=\s*['"]all['"];?$/,
    );
    expect(link.getAttribute("href")).toBe(IBM_PLEX_SANS);
  });

  it("does not request Inter from Google", () => {
    for (const link of googleFontLinks()) {
      expect(link.getAttribute("href")).not.toMatch(/family=Inter\b/);
    }
  });

  it("keeps the font link after the global stylesheet", () => {
    expect(indexHtml).toContain(GLOBAL_STYLESHEET);
    expect(
      indexHtml.indexOf('href="https://fonts.googleapis.com'),
    ).toBeGreaterThan(indexHtml.indexOf(GLOBAL_STYLESHEET));
  });

  it("opens no early connection to a Google host", () => {
    const hints = head().querySelectorAll(
      'link[rel~="preconnect"], link[rel~="dns-prefetch"]',
    );
    const googleHints = [...hints]
      .map((link) => link.getAttribute("href") || "")
      .filter((href) => GOOGLE_HOST.test(href));
    expect(googleHints).toEqual([]);
  });
});
