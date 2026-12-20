import { readdirSync, readFileSync, existsSync } from "node:fs";
import { join, relative, resolve } from "node:path";
import process from "node:process";

import { describe, expect, it } from "vitest";

import {
  YOUR_CODE_ADMIN_URL,
  YOUR_CODE_DOCS_URL,
} from "src/sections/develop-detail/Experiment/sdkRunner";

// The docs pages the product links or cites live in this repository, under
// docs/. A link that names a missing file or section, or that is pinned to a
// commit no branch carries, sends the user to a GitHub 404.

const FRONTEND = process.cwd();
const REPO = resolve(FRONTEND, "..");
const BLOB = "https://github.com/future-agi/future-agi/blob/";
const LINK =
  /https:\/\/github\.com\/future-agi\/future-agi\/blob\/([^/\s"'`]+)\/((?:docs\/[^\s"'`#)]+|INSTALLATION\.md))(?:#([A-Za-z0-9_-]+))?/g;
const IS_TEST = /(__tests__|\.test\.|\.spec\.|\.stories\.)/;

const read = (path) => readFileSync(resolve(REPO, path), "utf8");

// GitHub's heading anchor: lower case, punctuation dropped, spaces to hyphens.
const slug = (heading) =>
  heading
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s_-]/gu, "")
    .replace(/\s/g, "-");

const anchors = (path) =>
  read(path)
    .split("\n")
    .filter((line) => /^#{1,6}\s/.test(line))
    .map((line) => slug(line.replace(/^#{1,6}\s+/, "")));

const headings = (path) =>
  read(path)
    .split("\n")
    .filter((line) => /^#{1,6}\s/.test(line))
    .map((line) => line.replace(/^#{1,6}\s+/, "").trim());

function sourceFiles(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      return entry.name === "node_modules" ? [] : sourceFiles(full);
    }
    return /\.(js|jsx|ts|tsx)$/.test(entry.name) && !IS_TEST.test(full)
      ? [full]
      : [];
  });
}

function parse(url) {
  const match = new RegExp(LINK.source).exec(url);
  return match && { ref: match[1], path: match[2], anchor: match[3] };
}

const productLinks = sourceFiles(resolve(FRONTEND, "src")).flatMap((file) =>
  [...readFileSync(file, "utf8").matchAll(LINK)].map((match) => ({
    file: relative(REPO, file),
    url: match[0],
  })),
);

describe("docs pages the product links", () => {
  it("finds the GitHub docs links in the product source", () => {
    expect(productLinks.map(({ url }) => parse(url).path)).toEqual(
      expect.arrayContaining([
        "docs/experiments/your-code.md",
        "docs/gateway/mcp.md",
        "INSTALLATION.md",
      ]),
    );
  });

  it.each(productLinks.map((link) => [link.file, link.url]))(
    "%s links %s on a branch, to a file and section that exist",
    (_file, url) => {
      const { ref, path, anchor } = parse(url);
      expect(ref).toMatch(/^(main|dev)$/);
      expect(existsSync(resolve(REPO, path))).toBe(true);
      if (anchor) expect(anchors(path)).toContain(anchor);
    },
  );

  it("Your code links its guide and the administrators section", () => {
    for (const url of [YOUR_CODE_DOCS_URL, YOUR_CODE_ADMIN_URL]) {
      expect(url.startsWith(BLOB)).toBe(true);
      const { ref, path, anchor } = parse(url);
      expect(ref).toBe("main");
      expect(existsSync(resolve(REPO, path))).toBe(true);
      if (anchor) expect(anchors(path)).toContain(anchor);
    }
    expect(parse(YOUR_CODE_ADMIN_URL).anchor).toBe("for-administrators");
  });

  it("the refusal codes the frontend handles are in the reference it cites", () => {
    const source = read("frontend/src/utils/refusal.js");
    expect(source).toContain("docs/reference/refusal-codes.md");
    const reference = read("docs/reference/refusal-codes.md");
    const codes = [...source.matchAll(/^ {2}([A-Z][A-Z_]+): Object\.freeze/gm)];
    expect(codes.length).toBeGreaterThan(0);
    for (const [, code] of codes) expect(reference).toContain(`\`${code}\``);
  });

  it("the MCP clients notice names a section of the MCP guide", () => {
    const source = read(
      "frontend/src/sections/gateway/mcp/clients/clientStatus.js",
    );
    const cited = /docs\/gateway\/mcp\.md, section "([^"]+)"/.exec(source);
    expect(cited).not.toBeNull();
    expect(headings("docs/gateway/mcp.md")).toContain(cited[1]);
  });

  it("the catalog README's API-key contract exists", () => {
    expect(read("agentcc-gateway/cmd/agentcc-catalog/readme.go")).toContain(
      "docs/connectors/ee-projection-api-key.md",
    );
    expect(
      existsSync(resolve(REPO, "docs/connectors/ee-projection-api-key.md")),
    ).toBe(true);
  });

  it("the annotation plan names no person's email address", () => {
    const plan = read(
      "futureagi/docs/annotation-queues/hardening-deprecation/PLAN.md",
    );
    expect(plan).not.toMatch(/[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z.]{2,}/);
  });
});
