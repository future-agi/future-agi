import { describe, expect, it, vi } from "vitest";

// Vite and its compiler plugins load esbuild / swc, which cannot run under the
// jsdom test environment; only the build options matter here.
vi.mock("vite", () => ({ defineConfig: (config) => config }));
vi.mock("@vitejs/plugin-react-swc", () => ({
  default: () => ({ name: "vite:react-swc" }),
}));
vi.mock("vite-plugin-checker", () => ({
  default: () => ({ name: "vite-plugin-checker" }),
}));

describe("vite config module preload", () => {
  // Each lazy chunk's static JS imports start with the chunk itself instead of
  // one import level per round trip.
  it("preloads JS dependencies without the polyfill", async () => {
    const { default: config } = await import("../../../vite.config.js");
    const { modulePreload } = config.build;
    expect(modulePreload).not.toBe(false);
    expect(modulePreload).toEqual({ polyfill: false });
    expect(modulePreload.resolveDependencies).toBeUndefined();
  });
});
