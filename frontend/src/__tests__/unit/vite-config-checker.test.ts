import { describe, expect, it, vi } from "vitest";

const checkerMock = vi.fn(() => ({ name: "vite-plugin-checker" }));

vi.mock("vite", () => ({ defineConfig: (config: unknown) => config }));
vi.mock("@vitejs/plugin-react-swc", () => ({
  default: () => ({ name: "vite:react-swc" }),
}));
vi.mock("vite-plugin-checker", () => ({
  default: checkerMock,
}));

describe("vite config checker plugin", () => {
  it("disables vite-plugin-checker during production builds while keeping dev serve linting", async () => {
    vi.resetModules();
    checkerMock.mockClear();
    const prevVitest = process.env.VITEST;
    delete process.env.VITEST;
    try {
      await import("../../../vite.config.js");
    } finally {
      if (prevVitest === undefined) {
        delete process.env.VITEST;
      } else {
        process.env.VITEST = prevVitest;
      }
    }

    expect(checkerMock).toHaveBeenCalledTimes(1);
    expect(checkerMock).toHaveBeenCalledWith(
      expect.objectContaining({
        enableBuild: false,
        overlay: false,
      }),
    );
  });
});
