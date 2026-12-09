// The public review route requires either the prototype build or an actual
// integration claim; all-on flags cannot authorize this capability surface.
// The existing leak scanner remains a separate integration gate.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";
import {
  PROTOTYPE_ONLY_CHUNKS,
  prototypeChunksOf,
} from "../../../scripts/prototype-leak-scan.mjs";

const routes = readFileSync(
  resolve(process.cwd(), "src", "routes/sections/index.jsx"),
  "utf8",
);
const STATIC_GATE =
  /const PROTOTYPE_BUILD =\s*import\.meta\.env\.VITE_ENVIRONMENT === "local" &&\s*import\.meta\.env\.VITE_PROTOTYPE_MODE === "true";/;

describe("the review link door", () => {
  it("loads for a prototype build, shown unreleased parts or a real review claim", () => {
    expect(routes).toMatch(STATIC_GATE);
    expect(routes).toMatch(
      /const ReviewLinkPage =\s*PROTOTYPE_BUILD \|\|\s*SHOW_UNRELEASED_PARTS \|\|\s*madeRealSurfaceIds\(\)\.has\("dataset\.collab\.reviews"\)\s*\?\s*lazyWithRetry\(\(\) => import\("src\/pages\/review-link\/ReviewLinkPage"\)\)\s*:\s*null;/,
    );
    expect(
      routes.match(/import\("src\/pages\/review-link\/ReviewLinkPage"\)/g),
    ).toHaveLength(1);
  });

  it("its route exists only when the page is loaded", () => {
    expect(routes).toMatch(
      /\.\.\.\(ReviewLinkPage\s*\?\s*\[\s*\{\s*path: "\/review\/:token",/,
    );
    expect(routes.match(/path: "\/review\/:token"/g)).toHaveLength(1);
  });

  it("allows the server-backed page chunk while still rejecting prototype chunks", () => {
    expect(PROTOTYPE_ONLY_CHUNKS).not.toContain("ReviewLinkPage-");
    expect(
      prototypeChunksOf([
        "assets/ReviewLinkPage-a1b2c3.js",
        "assets/ReviewLinkView-a1b2c3.js",
        "assets/index-a1b2c3.js",
        "assets/PrototypeLabel-a1b2c3.js",
      ]),
    ).toEqual(["assets/PrototypeLabel-a1b2c3.js"]);
  });
});
