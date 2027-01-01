import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";
import { localProviderLogo } from "src/utils/localProviderLogo";

const PUBLIC_DIR = path.join(process.cwd(), "public");
const DEEPGRAM_LOGO = "/assets/provider-logos/deepgram-2026.svg";
const EARLIER_DEEPGRAM_LOGO = "/assets/provider-logos/deepgram.svg";
const CONNECTOR_ICON = "/assets/icons/apps/deepgram.svg";

const readPublic = (url) => fs.readFileSync(path.join(PUBLIC_DIR, url));
const sha256 = (bytes) => createHash("sha256").update(bytes).digest("hex");
const pathData = (svg) =>
  [...svg.matchAll(/<path\b[^>]*\sd="([^"]+)"/g)].map((match) => match[1]);

describe("localProviderLogo: Deepgram", () => {
  it.each([
    ["the provider id", "deepgram"],
    ["the server's enum name", "DEEPGRAM"],
    ["a provider object", { provider: "deepgram" }],
  ])("resolves %s to the current mark", (_, value) => {
    expect(localProviderLogo(value)).toBe(DEEPGRAM_LOGO);
  });

  it("draws the same mark as the connector icon, filled green", () => {
    const svg = readPublic(DEEPGRAM_LOGO).toString("utf8");
    const connectorIcon = readPublic(CONNECTOR_ICON).toString("utf8");

    expect(pathData(svg)).toHaveLength(1);
    expect(pathData(svg)).toEqual(pathData(connectorIcon));
    expect(pathData(svg)[0]).toMatch(/^M0 21\.326/);
    expect(svg).not.toContain("M11.203 24");
    expect(svg).toContain('viewBox="0 0 24 24"');
    expect(svg).toContain('fill="#13ef93"');
  });

  it("is pinned by its SHA-256 in the manifest", () => {
    const { assets } = JSON.parse(
      readPublic("/assets/provider-logos/manifest.json").toString("utf8"),
    );
    const entries = assets.filter(({ providers }) =>
      providers.includes("DEEPGRAM"),
    );

    expect(entries).toHaveLength(1);
    expect(entries[0].path).toBe(DEEPGRAM_LOGO);
    expect(entries[0].sha256).toBe(sha256(readPublic(DEEPGRAM_LOGO)));
  });

  // Browsers cache /assets/ for a year, so the earlier file keeps its bytes.
  it("keeps the earlier file unchanged for pages that still request it", () => {
    expect(sha256(readPublic(EARLIER_DEEPGRAM_LOGO))).toBe(
      "df235184321867637131a2cd24d7f887cc94d45630389132a3198e071659b76e",
    );
  });
});
