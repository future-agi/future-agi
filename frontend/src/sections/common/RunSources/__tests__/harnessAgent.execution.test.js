// agent.py of an agent harness, run for real: a stand-in CLI answers in the
// harness's own format, and run_and_upload.py uploads what target(row) returns.
import { execFileSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import process from "node:process";
import { afterEach, describe, expect, it } from "vitest";
import { catalogEntry, entriesFor } from "../catalog";
import { harnessAgentFile, harnessInstallLine } from "../snippets/harnessAgent";
import { ROWS, execute, uploadedItems } from "./runnerUploadFixture";

const dirs = [];
afterEach(() => {
  for (const dir of dirs.splice(0))
    rmSync(dir, { recursive: true, force: true });
});
const folder = () => {
  const dir = mkdtempSync(join(tmpdir(), "harness-agent-"));
  dirs.push(dir);
  return dir;
};

// Claude Code's stream: a turn that calls a tool, its result, the answer.
const CLAUDE = `#!/usr/bin/env python3
import json, os, sys
task = sys.argv[sys.argv.index("-p") + 1]
if "question 3" in task:
    sys.exit("the model refused")
open("notes.txt", "a").write("changed")
say = lambda **event: print(json.dumps(event))
say(type="assistant", message={"model": "m", "content": [
    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]})
say(type="user", message={"content": [
    {"type": "tool_result", "tool_use_id": "t1", "content": sorted(os.listdir("."))}]})
say(type="result", result="answer to: " + task, total_cost_usd=0.02,
    usage={"input_tokens": 10, "output_tokens": 5}, is_error=False)
`;

/** agent.py of a harness whose CLI is the stand-in `source`. */
function agentWith(id, source, name) {
  const cli = join(folder(), name);
  writeFileSync(cli, source, { mode: 0o755 });
  const file = harnessAgentFile({
    entry: catalogEntry(id),
    inputColumn: "question",
  });
  const mine = file.replace(`    "${name}",`, `    ${JSON.stringify(cli)},`);
  expect(mine).not.toBe(file);
  return mine;
}

/** Runs target(row) with a tracer that records span names; its result. */
function target(agent, row, env = {}) {
  const dir = folder();
  writeFileSync(join(dir, "agent.py"), agent);
  writeFileSync(
    join(dir, "drive.py"),
    `
import contextlib, json, sys, types
names = []

@contextlib.contextmanager
def span(name, **kw):
    names.append(name)
    yield types.SimpleNamespace(end=lambda **kw: None)

tracer = types.SimpleNamespace(start_as_current_span=span)
sys.modules["opentelemetry"] = types.SimpleNamespace(
    trace=types.SimpleNamespace(get_tracer=lambda name: tracer))
sys.path.insert(0, ${JSON.stringify(dir)})
import agent
try:
    out = agent.target(json.loads(sys.argv[1]))
    print(json.dumps({"text": out.text, "cost_usd": out.cost_usd, "spans": names}))
except Exception as exc:
    print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
`,
  );
  const out = execFileSync(
    "python3",
    ["-I", join(dir, "drive.py"), JSON.stringify(row)],
    { env: { PATH: process.env.PATH, ...env }, encoding: "utf8" },
  );
  return JSON.parse(out.trim().split("\n").at(-1));
}

describe("agent.py of an agent harness", () => {
  it.each(entriesFor("harness").map((e) => [e.id]))(
    "is valid Python for %s, with the row's task in its command",
    (id) => {
      const dir = folder();
      const file = harnessAgentFile({ entry: catalogEntry(id) });
      writeFileSync(join(dir, "agent.py"), file);
      execFileSync("python3", ["-m", "py_compile", "agent.py"], { cwd: dir });
      expect(file).toMatch(/COMMAND = \[[^\]]*"\{task\}",/);
      expect(file).not.toMatch(/undefined|\[object/);
      if (id !== "custom_command")
        expect(harnessInstallLine(catalogEntry(id))).toMatch(
          /^(npm i -g|pip install|curl) /,
        );
    },
  );

  it("returns the CLI's answer and cost, and records its steps", () => {
    const task = 'say "hi"; $(rm -rf x) {task}';
    expect(
      target(agentWith("claude_code", CLAUDE, "claude"), { question: task }),
    ).toEqual({
      text: `answer to: ${task}`,
      cost_usd: 0.02,
      spans: ["model turn", "tool Bash"],
    });
  });

  it("works on a copy of AGENT_WORKDIR, never on the folder itself", () => {
    const repo = folder();
    mkdirSync(join(repo, "src"));
    writeFileSync(join(repo, "notes.txt"), "mine");
    const agent = agentWith(
      "claude_code",
      CLAUDE.replace('"answer to: " + task', 'str(os.listdir("."))'),
      "claude",
    );
    const { text } = target(agent, { question: "q" }, { AGENT_WORKDIR: repo });
    expect(text).toContain("'src'");
    expect(readFileSync(join(repo, "notes.txt"), "utf8")).toBe("mine");
    expect(existsSync(join(repo, ".fi"))).toBe(false);
  });

  it("fails the try, with the reason, when the CLI does", () => {
    const agent = agentWith("claude_code", CLAUDE, "claude");
    expect(target(agent, { question: "question 3" }).error).toBe(
      "RuntimeError: exit code 1: the model refused",
    );
    expect(target(agent, { question: "" }).error).toBe(
      "ValueError: the row has no question",
    );
    const missing = harnessAgentFile({
      entry: catalogEntry("claude_code"),
      inputColumn: "question",
    }).replace('    "claude",', '    "no-such-cli-here",');
    expect(target(missing, { question: "q" }).error).toBe(
      "RuntimeError: no-such-cli-here is not installed or not on PATH",
    );
  });

  it("reads a custom command's output as its answer", () => {
    const agent = agentWith(
      "custom_command",
      '#!/usr/bin/env python3\nimport sys\nprint("did", sys.argv[2])\n',
      "your-agent",
    );
    expect(target(agent, { question: "a b" })).toMatchObject({
      text: "did a b",
      cost_usd: null,
    });
  });

  it("is uploaded row by row by run_and_upload.py", async () => {
    const done = await execute("Python", {
      agent: agentWith("claude_code", CLAUDE, "claude"),
    });
    expect(done.code, done.stderr).toBe(0);
    expect(uploadedItems(done)).toEqual([
      expect.objectContaining({
        example_id: ROWS[0],
        status: "completed",
        output: "answer to: question 1",
        cost: 0.02,
      }),
      expect.objectContaining({
        example_id: ROWS[1],
        status: "completed",
        output: "answer to: question 2",
      }),
      expect.objectContaining({
        example_id: ROWS[2],
        status: "failed",
        output: null,
        error: "RuntimeError: exit code 1: the model refused",
      }),
    ]);
  });
});
