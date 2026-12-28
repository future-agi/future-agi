import { execFileSync } from "node:child_process";
import {
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import process from "node:process";
import { afterEach, describe, expect, it } from "vitest";

import {
  KEY_FILE_COMMAND,
  isWhereExpected,
  takesKeys,
  terminalDeployCommand,
} from "../terminalDeploy";

const SCOPE = {
  organizationId: "6ef9de0f-25d6-48c3-a2f9-4fede7e7e2c7",
  workspaceId: "17eabe18-3f75-43d5-9ce2-96ed47863132",
};
const homes = [];
const newHome = () => {
  homes.push(mkdtempSync(path.join(os.tmpdir(), "terminal-deploy-")));
  return homes.at(-1);
};
afterEach(() => {
  for (const home of homes.splice(0))
    rmSync(home, { recursive: true, force: true });
});

/** What a shell hands to `omega` when `line` is pasted: its address and its words. */
function pasted(line) {
  const omega = `omega() { printf '%s\\0' "$OMEGA_PLATFORM_FA_URL" "$@"; }`;
  const out = execFileSync("sh", ["-c", `${omega}\n${line}`], {
    encoding: "utf8",
    env: { HOME: "/home/me", PATH: process.env.PATH },
  });
  const [address, ...words] = out.split("\0").slice(0, -1);
  return { address, words };
}

describe("omega deploy --platform, as the page prints it", () => {
  it("goes to the stack and the workspace of the page", () => {
    const line = terminalDeployCommand({
      origin: "http://localhost:3000",
      scope: SCOPE,
    });
    expect(pasted(line)).toEqual({
      address: "http://localhost:3000",
      words: [
        "deploy",
        "--platform",
        "--token-file",
        "/home/me/.future-agi-key",
        "--org",
        SCOPE.organizationId,
        "--workspace",
        SCOPE.workspaceId,
      ],
    });
  });

  it("begins with the command itself where that is the address it knows", () => {
    const line = terminalDeployCommand({ origin: "https://app.futureagi.com" });
    expect(line).toBe("omega deploy --platform --token-file ~/.future-agi-key");
  });

  it("carries what the form says, whatever stands in it", () => {
    const line = terminalDeployCommand({
      origin: "https://ai.example.com",
      project: {
        name: "support-bot",
        env: { TONE: "it's $HOME `date`", TWO_LINES: "a\nb", EMPTY: "" },
        secretRefs: ["SHOP_KEY", "MODEL_KEY"],
        studio: false,
      },
    });
    expect(pasted(line).words.slice(4)).toEqual([
      "--name",
      "support-bot",
      "--env",
      "TONE=it's $HOME `date`",
      "--env",
      "TWO_LINES=a\nb",
      "--env",
      "EMPTY=",
      "--secret",
      "SHOP_KEY",
      "--secret",
      "MODEL_KEY",
      "--no-studio",
    ]);
  });

  it("leaves out an id that the command refuses", () => {
    const line = terminalDeployCommand({
      origin: "https://ai.example.com",
      scope: { organizationId: "a b; echo", workspaceId: null },
    });
    expect(line).not.toMatch(/--org|--workspace|echo/);
  });

  it("reads its key from a file of two lines that only its owner can read", () => {
    const home = newHome();
    execFileSync("sh", ["-c", KEY_FILE_COMMAND], {
      env: {
        HOME: home,
        PATH: process.env.PATH,
        FI_API_KEY: "the-key",
        FI_SECRET_KEY: "the-secret",
      },
    });
    const file = path.join(home, ".future-agi-key");
    expect(readFileSync(file, "utf8")).toBe("the-key\nthe-secret\n");
    expect(statSync(file).mode & 0o077).toBe(0);
  });

  it("writes no empty key file where the key is not in the shell", () => {
    const home = newHome();
    const run = () =>
      execFileSync("sh", ["-c", KEY_FILE_COMMAND], {
        env: { HOME: home, PATH: process.env.PATH, FI_API_KEY: "the-key" },
        stdio: "pipe",
      });
    expect(run).toThrow(/FI_SECRET_KEY/);
    expect(readdirSync(home)).toEqual([]);
  });
});

describe("An address the command takes a key to", () => {
  it.each([
    ["https://app.futureagi.com", true],
    ["https://ai.example.com:8443", true],
    ["http://localhost:3000", true],
    ["http://127.0.0.1:3000", true],
    ["http://[::1]:3000", true],
    ["http://ai.example.com", false],
    ["http://10.0.0.4:3000", false],
    ["http://localhost.example.com", false],
    ["null", false],
  ])("%s: %s", (origin, answer) => {
    expect(takesKeys(origin)).toBe(answer);
  });

  it("has the gateway where the command looks for it", () => {
    expect(isWhereExpected("https://ai.example.com")).toBe(true);
  });
});
