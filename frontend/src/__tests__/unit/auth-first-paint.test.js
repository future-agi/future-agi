import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";
import { JSDOM } from "jsdom";
import { describe, expect, it, vi } from "vitest";

// Vite and its compiler plugins load esbuild / swc, which cannot run under the
// jsdom test environment.
vi.mock("vite", () => ({ defineConfig: (config) => config }));
vi.mock("@vitejs/plugin-react-swc", () => ({
  default: () => ({ name: "vite:react-swc" }),
}));
vi.mock("vite-plugin-checker", () => ({
  default: () => ({ name: "vite-plugin-checker" }),
}));

// The login and register pages are the first thing most visitors load: nothing
// remote may block their first paint, and the boot splash must paint at once.
const globalCss = readFileSync(resolve(cwd(), "src/global.css"), "utf8");
const indexHtml = readFileSync(resolve(cwd(), "index.html"), "utf8");

const GLOBAL_STYLESHEET = '<link rel="stylesheet" href="/src/global.css" />';
const IBM_PLEX_SANS =
  "https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:ital,wght@0,100;0,200;0,300;0,400;0,500;0,600;0,700;1,100;1,200;1,300;1,400;1,500;1,600;1,700&display=swap";

const head = () => new JSDOM(indexHtml).window.document;
const googleFontLinks = () => [
  ...head().querySelectorAll('link[href*="fonts.googleapis.com"]'),
];
const splashRule = () =>
  /#boot-splash\s*\{[^}]*\}/.exec(indexHtml)?.[0] ?? "";

describe("fonts on the first paint", () => {
  it("global.css imports no remote stylesheet", () => {
    expect(globalCss).not.toMatch(/@import\s+(url\(\s*)?["']?https?:/);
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
    expect(
      indexHtml.indexOf('href="https://fonts.googleapis.com'),
    ).toBeGreaterThan(indexHtml.indexOf(GLOBAL_STYLESHEET));
  });

  it("does not request Inter from Google", () => {
    for (const link of googleFontLinks()) {
      expect(link.getAttribute("href")).not.toMatch(/family=Inter\b/);
    }
  });

  it("opens no early connection to a Google host", () => {
    const hints = [
      ...head().querySelectorAll(
        'link[rel~="preconnect"], link[rel~="dns-prefetch"]',
      ),
    ].map((link) => link.getAttribute("href") || "");
    expect(hints.filter((href) => /google|gstatic/.test(href))).toEqual([]);
  });

  it("does not preload the hero image for every route", () => {
    expect(head().querySelector('link[rel="preload"]')).toBeNull();
    expect(indexHtml).not.toContain("img_observe_auth");
  });
});

describe("boot splash", () => {
  it("paints on the first frame, with no fade-in delay", () => {
    const rule = splashRule();
    expect(rule).toContain("position: fixed");
    expect(rule).not.toMatch(/animation/);
    expect(rule).not.toMatch(/opacity:\s*0/);
    expect(indexHtml).not.toContain("boot-in");
    expect(indexHtml).not.toMatch(/animation-delay/);
  });

  it("keeps the loading line animation", () => {
    expect(indexHtml).toContain("animation: boot-line 1.4s");
  });
});

describe("vite build", () => {
  it("keeps modulePreload off so chunks do not compete with the hero image", async () => {
    vi.resetModules();
    const { default: config } = await import("../../../vite.config.js");
    expect(config.build.modulePreload).toBe(false);
  });
});
