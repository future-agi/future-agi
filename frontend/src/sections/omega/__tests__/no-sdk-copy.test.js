import { describe, expect, it } from "vitest";

import { readCode, relative, sources, sweep } from "./copy-sweep";

// Parity P22, the SDK switch's off state on the tree itself. No SDK package is
// published yet (Python `futureagi`, TypeScript `@future-agi/sdk`), so no
// Sandboxes or Deployments page may name an SDK, a client call or a package
// install unless that file reads the switch the release declares at publish
// (OMEGA_PART.SDK_PYTHON / SDK_TYPESCRIPT, shell/switches.js codeTabs). The
// REST curl panels (P11) are allowed: curl is not an SDK.

// code/ holds the panels both tabs open (P11): its SDK tabs sit behind the
// same switch.
const SCOPES = ["sandboxes/", "deployments/", "code/"];

const SDK_WORDS = [
  /\bSDKs?\b/,
  /@future-agi\/sdk\b/,
  /\bpip3?\s+install\b/,
  /\b(?:npm|yarn|pnpm)\s+(?:i|install|add)\b/,
  /\bfrom\s+futureagi\s+import\b/,
  /\bclient\.(?:sandboxes|deployments|runs)\b/,
];

const GATES = ["OMEGA_PART.SDK_PYTHON", "OMEGA_PART.SDK_TYPESCRIPT"];

// File -> the number of SDK-naming hits it holds, each checked to sit behind
// a gate. P11's SDK tabs: sdkSnippets.js returns null for a tab whose release
// part (OMEGA_PART.SDK_PYTHON / SDK_TYPESCRIPT) the server has not reported.
const GATED = {
  "code/sdkSnippets.js": { self: true, lines: 24 },
  "sandboxes/SandboxesListPage.jsx": { self: true, lines: 1 },
  "sandboxes/components/SandboxSdkModal.jsx": { importers: true, lines: 4 },
  "sandboxes/images/ImageRegistryView.jsx": { importers: true, lines: 3 },
};

// Third-party agent frameworks (OpenAI Agents SDK, Anthropic Agent SDK, MCP
// server SDK) named in the deployment auto-detect catalog, not Future AGI's
// unpublished SDK. Pinned to its exact count so any new stray line fails.
const THIRD_PARTY_FRAMEWORKS = {
  "deployments/new/AnyAgentFrameworkPanel.jsx": 3,
};

const files = sources().filter((file) =>
  SCOPES.some((scope) => relative(file).startsWith(scope)),
);
const codeOf = new Map(files.map((file) => [relative(file), readCode(file)]));

function importersOf(target) {
  const base = target
    .split("/")
    .pop()
    .replace(/\.jsx?$/, "");
  const spec = new RegExp(`from ["'][^"']*/${base}["']`);
  return [...codeOf.entries()]
    .filter(([file, code]) => file !== target && spec.test(code))
    .map(([file]) => file);
}

describe("No Sandboxes or Deployments page names an unpublished SDK", () => {
  it("reads the two tabs' sources", () => {
    expect(files.length).toBeGreaterThan(40);
  });

  it("names an SDK only in a listed file that reads the publish switch", () => {
    const hits = sweep(files, SDK_WORDS);
    const stray = hits
      .filter((hit) => !GATED[hit.file] && !THIRD_PARTY_FRAMEWORKS[hit.file])
      .map((hit) => `${hit.file}:${hit.line}: ${hit.text}`);
    expect(stray).toEqual([]);
    for (const [file, gate] of Object.entries(GATED)) {
      const code = codeOf.get(file);
      if (gate.self) {
        expect(
          GATES.some((g) => code.includes(g)),
          `${file} reads an SDK switch`,
        ).toBe(true);
      }
      if (gate.importers) {
        const importers = importersOf(file);
        expect(importers.length, `${file} has an importer`).toBeGreaterThan(0);
        for (const importer of importers) {
          expect(
            GATES.some((g) => codeOf.get(importer).includes(g)),
            `${importer} imports ${file} behind an SDK switch`,
          ).toBe(true);
        }
      }
      expect(hits.filter((hit) => hit.file === file)).toHaveLength(gate.lines);
    }
    for (const [file, lines] of Object.entries(THIRD_PARTY_FRAMEWORKS)) {
      expect(hits.filter((hit) => hit.file === file)).toHaveLength(lines);
    }
  });

  it("would catch the words it guards", () => {
    const planted = [
      "pip install futureagi",
      "npm install @future-agi/sdk",
      "Use the Python SDK",
      "from futureagi import Client",
      "await client.sandboxes.create()",
    ];
    for (const text of planted) {
      expect(
        SDK_WORDS.some((pattern) => pattern.test(text)),
        text,
      ).toBe(true);
    }
    expect(SDK_WORDS.some((pattern) => pattern.test("curl -s -X POST"))).toBe(
      false,
    );
  });
});
