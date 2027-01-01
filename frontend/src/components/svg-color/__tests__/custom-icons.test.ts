import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const PUBLIC_CUSTOM_ICONS_DIR = path.resolve(
  process.cwd(),
  "public/assets/icons/custom",
);

describe("custom SVG icon assets", () => {
  it("includes lucide--x.svg matching the lucide custom icon format", () => {
    const iconPath = path.join(PUBLIC_CUSTOM_ICONS_DIR, "lucide--x.svg");
    expect(fs.existsSync(iconPath)).toBe(true);
    const svg = fs.readFileSync(iconPath, "utf8").trim();
    expect(svg).toMatch(/^<svg\b[^>]*viewBox="0 0 24 24"[^>]*>/);
    expect(svg).toContain('d="M18 6L6 18M6 6l12 12"');
    expect(svg).toMatch(/<\/svg>$/);
  });

  it("provides every custom SVG icon referenced by nav-vertical and LiveCallMonitor", () => {
    const callers = [
      "src/layouts/dashboard/nav-vertical.jsx",
      "src/components/live-call-monitor/LiveCallMonitor.jsx",
    ];
    const refRe = /\/assets\/icons\/custom\/([A-Za-z0-9_.-]+\.svg)/g;

    for (const rel of callers) {
      const content = fs.readFileSync(path.resolve(process.cwd(), rel), "utf8");
      const matches = [...content.matchAll(refRe)].map((m) => m[1]);
      expect(matches.length).toBeGreaterThan(0);
      for (const fileName of matches) {
        expect(
          fs.existsSync(path.join(PUBLIC_CUSTOM_ICONS_DIR, fileName)),
          `${rel} references missing custom icon ${fileName}`,
        ).toBe(true);
      }
    }
  });
});
