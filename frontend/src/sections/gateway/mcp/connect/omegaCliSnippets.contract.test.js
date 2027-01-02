// Every Omega CLI command the console shows must be one the released CLI
// accepts. The contract is omega-cli-mcp-contract.json (Omega CLI v1.0.1,
// packages/cli/src/mcp-command.ts); this test tokenizes each snippet and fails
// on an unknown subcommand or flag, `--transport` without `--url`, or `login`
// with a flag other than --scope, --paste or --json.
import { describe, expect, it } from "vitest";

import contract from "../testing/omega-cli-mcp-contract.json";
import { clientInstalls } from "./clientInstalls";
import { buildMcpClientConfigs } from "../../../settings/mcp-server/clientSetupSnippets";
import {
  buildMcpEndpointUrl,
  buildUniversalClientSnippet,
} from "../../connectors/components/universalMcpExposure";

const LOGIN_FLAGS = ["--scope", "--paste", "--json"];

// Shell-like word splitting: single and double quotes, backslash escapes.
function words(segment) {
  const out = [];
  let cur = "";
  let has = false;
  let quote = null;
  for (let i = 0; i < segment.length; i += 1) {
    const ch = segment[i];
    if (quote === "'") {
      if (ch === "'") quote = null;
      else cur += ch;
    } else if (quote === '"') {
      if (ch === '"') quote = null;
      else if (ch === "\\" && i + 1 < segment.length) cur += segment[(i += 1)];
      else cur += ch;
    } else if (ch === "'" || ch === '"') {
      quote = ch;
      has = true;
    } else if (ch === "\\" && i + 1 < segment.length) {
      cur += segment[(i += 1)];
      has = true;
    } else if (/\s/.test(ch)) {
      if (has || cur) out.push(cur);
      cur = "";
      has = false;
    } else {
      cur += ch;
      has = true;
    }
  }
  if (quote) throw new Error(`Unterminated quote in: ${segment}`);
  if (has || cur) out.push(cur);
  return out;
}

// Every `omega ...` command in a snippet or a note: comment lines dropped,
// line continuations joined, split on newlines, &&, ||, ; and backticks.
function omegaCommands(text) {
  if (typeof text !== "string") return [];
  const joined = text
    .replace(/\\\r?\n/g, " ")
    .split(/\r?\n/)
    .filter((line) => !/^\s*(#|\/\/)/.test(line))
    .join("\n");
  const commands = [];
  for (const piece of joined.split(/\n|&&|\|\||;|`/)) {
    const at = piece.search(/(^|\s)omega\s/);
    if (at < 0) continue;
    commands.push(words(piece.slice(at).trim()));
  }
  return commands;
}

function contractViolations(argv) {
  const problems = [];
  if (argv[0] !== contract.cli) return problems;
  if (argv[1] !== contract.command) {
    problems.push(`unknown command: omega ${argv[1] ?? ""}`);
    return problems;
  }
  const sub = argv[2];
  const allowed = contract.subcommands[sub];
  if (!allowed) {
    problems.push(`unknown subcommand: omega mcp ${sub ?? ""}`);
    return problems;
  }
  const flags = [];
  argv.slice(3).forEach((token, index, rest) => {
    if (!token.startsWith("-")) return;
    const [flag, inline] = token.split(/=(.*)/s);
    flags.push(flag);
    if (!allowed.includes(flag)) {
      problems.push(`unknown flag for omega mcp ${sub}: ${flag}`);
    }
    if (flag === "--transport") {
      const value = inline ?? rest[index + 1];
      if (!contract.transportValues.includes(value)) {
        problems.push(`--transport value not accepted: ${value}`);
      }
    }
  });
  if (flags.includes("--transport") && !flags.includes("--url")) {
    problems.push("--transport without --url");
  }
  if (sub === "login") {
    for (const flag of flags) {
      if (!LOGIN_FLAGS.includes(flag)) {
        problems.push(`omega mcp login does not accept ${flag}`);
      }
    }
  }
  return problems;
}

function check(label, text) {
  const commands = omegaCommands(text);
  const problems = commands.flatMap((argv) =>
    contractViolations(argv).map((p) => `${label}: ${p} (${argv.join(" ")})`),
  );
  return { commands, problems };
}

const METADATA = {
  authorization_endpoint:
    "https://api.example.test/agentcc/mcp-oauth/authorize",
  token_endpoint: "https://api.example.test/agentcc/mcp-oauth/token",
  registration_endpoint: "https://api.example.test/agentcc/mcp-oauth/register",
};

function universalSnippets() {
  const out = [];
  const clients = [
    "claude-code",
    "cursor",
    "windsurf",
    "vscode",
    "codex",
    "omega-cli",
    "sdk",
    "sdk-ts",
  ];
  for (const slug of ["", "docs-direct"]) {
    const mcpUrl = buildMcpEndpointUrl("https://gw.example.test/v1", slug);
    for (const clientId of clients) {
      for (const authMode of ["token", "oauth"]) {
        for (const [name, oauth] of [
          ["no-metadata", null],
          ["loading", { metadata: null, clientId: "", loading: true }],
          ["no-client-id", { metadata: METADATA, clientId: "" }],
          ["client-id", { metadata: METADATA, clientId: "omega-cli-dcr-1234" }],
        ]) {
          for (const visibility of [undefined, "all", "workspace"]) {
            out.push({
              label: `UniversalMcpModal ${clientId}/${authMode}/${slug || "mcp"}/${name}/${visibility || "-"}`,
              clientId,
              authMode,
              text: buildUniversalClientSnippet({
                clientId,
                mcpUrl,
                authMode,
                visibility,
                oauth,
              }),
            });
          }
        }
      }
    }
  }
  return out;
}

function clientInstallTexts() {
  const out = [];
  for (const clientOAuth of [true, false]) {
    for (const row of clientInstalls("https://gw.example.test/v1", "review", {
      clientOAuth,
    })) {
      out.push({
        label: `clientInstalls ${row.id} snippet`,
        id: row.id,
        text: row.snippet,
      });
      out.push({
        label: `clientInstalls ${row.id} note`,
        id: row.id,
        text: row.note,
      });
    }
  }
  return out;
}

describe("Omega CLI MCP snippet contract (Omega CLI v1.0.1)", () => {
  it("the fixture lists exactly the v1.0.1 subcommands", () => {
    expect(contract.version).toBe("1.0.1");
    expect(Object.keys(contract.subcommands).sort()).toEqual(
      [
        "list",
        "add",
        "add-json",
        "get",
        "enable",
        "disable",
        "test",
        "login",
        "logout",
        "remove",
        "serve",
      ].sort(),
    );
    expect(contract.subcommands.login).toEqual(LOGIN_FLAGS);
  });

  it("rejects commands the CLI refuses", () => {
    const bad = [
      "omega mcp connect futureagi --url https://x.test/mcp",
      "omega mcp add futureagi --transport http https://x.test/mcp",
      "omega mcp add futureagi --url https://x.test/mcp --token abc",
      "omega mcp login --url https://x.test/mcp",
      "omega mcp login futureagi --oauth-client-id abc",
      "omega mcp add futureagi --url https://x.test/mcp --transport websocket",
    ];
    for (const text of bad) {
      expect(check("fixture", text).problems, text).not.toEqual([]);
    }
    expect(
      check(
        "fixture",
        "omega mcp add futureagi --url 'https://x.test/mcp' --auth-token-env K && omega mcp test futureagi",
      ).problems,
    ).toEqual([]);
  });

  it("every Universal MCP dialog snippet uses only accepted commands and flags", () => {
    const all = universalSnippets();
    const problems = all.flatMap((s) => check(s.label, s.text).problems);
    expect(problems).toEqual([]);
    // The Omega CLI tab really produces commands in each mode.
    const omega = all.filter((s) => s.clientId === "omega-cli");
    for (const s of omega.filter((x) => x.authMode === "token")) {
      const subs = omegaCommands(s.text).map((argv) => argv[2]);
      expect(subs).toEqual(["add", "test"]);
    }
  });

  it("the Omega OAuth snippet adds the server with its OAuth settings before login", () => {
    const mcpUrl = buildMcpEndpointUrl(
      "https://gw.example.test",
      "docs-direct",
    );
    const text = buildUniversalClientSnippet({
      clientId: "omega-cli",
      mcpUrl,
      authMode: "oauth",
      oauth: { metadata: METADATA, clientId: "omega-cli-dcr-1234" },
    });
    const [add, login, test] = omegaCommands(text);
    expect(add.slice(0, 4)).toEqual(["omega", "mcp", "add", "future-agi-mcp"]);
    const value = (flag) => add[add.indexOf(flag) + 1];
    expect(value("--url")).toBe(mcpUrl);
    expect(value("--oauth-authorize")).toBe(METADATA.authorization_endpoint);
    expect(value("--oauth-token")).toBe(METADATA.token_endpoint);
    expect(value("--oauth-client-id")).toBe("omega-cli-dcr-1234");
    expect(value("--oauth-resource")).toBe(mcpUrl);
    expect(login).toEqual(["omega", "mcp", "login", "future-agi-mcp"]);
    expect(test).toEqual(["omega", "mcp", "test", "future-agi-mcp"]);
  });

  it("without a client ID or metadata the OAuth tab shows a note, not a command that cannot authorize", () => {
    const mcpUrl = buildMcpEndpointUrl("https://gw.example.test", "");
    for (const oauth of [
      null,
      { metadata: METADATA, clientId: "" },
      { metadata: METADATA, clientId: 'bad id"' },
      { metadata: METADATA, clientId: "id!x" },
      { metadata: METADATA, clientId: "id$(whoami)" },
      { metadata: METADATA, clientId: "id`x`" },
    ]) {
      const text = buildUniversalClientSnippet({
        clientId: "omega-cli",
        mcpUrl,
        authMode: "oauth",
        oauth,
      });
      expect(omegaCommands(text)).toEqual([]);
      expect(text.split("\n")).toHaveLength(1);
      expect(text).toContain("client ID");
    }
    expect(
      buildUniversalClientSnippet({
        clientId: "omega-cli",
        mcpUrl,
        authMode: "oauth",
        oauth: { metadata: METADATA, clientId: "" },
      }),
    ).toContain(METADATA.registration_endpoint);
  });

  it("every clientInstalls snippet and note uses only accepted commands and flags", () => {
    const all = clientInstallTexts();
    expect(all.flatMap((s) => check(s.label, s.text).problems)).toEqual([]);
    const omega = all.find(
      (s) => s.id === "omega" && s.label.endsWith("snippet"),
    );
    expect(omegaCommands(omega.text).map((argv) => argv[2])).toEqual([
      "add",
      "test",
    ]);
  });

  it("every settings clientSetupSnippets snippet uses only accepted commands and flags", () => {
    const configs = buildMcpClientConfigs("https://api.example.test/mcp");
    const problems = Object.entries(configs).flatMap(
      ([id, text]) => check(`clientSetupSnippets ${id}`, text).problems,
    );
    expect(problems).toEqual([]);
    expect(omegaCommands(configs.omegaCli)).toEqual([
      [
        "omega",
        "mcp",
        "add",
        "futureagi",
        "--url",
        "https://api.example.test/mcp",
        "--auth-token-env",
        "AGENTCC_API_KEY",
      ],
      ["omega", "mcp", "test", "futureagi"],
    ]);
  });
});
