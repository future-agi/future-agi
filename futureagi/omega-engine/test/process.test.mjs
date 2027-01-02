// The program as a process: how it starts and ends, and that it prints three words only.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import {
  BUNDLE,
  encode,
  greeted,
  launch,
  ROOT,
  startEngine,
} from "./support/engine.mjs";
import {
  frames,
  invalid,
  play,
  Run,
  START,
  tools,
  usable,
} from "./support/host.mjs";

const MARKER = "customer-text-7f3a";
const readJson = (path) => JSON.parse(readFileSync(join(ROOT, path), "utf8"));
const rankFrame = (more) => ({
  type: "memory.rank",
  protocol: 1,
  query: "parcel",
  limit: 5,
  records: [
    { id: "a", text: "the parcel depot", updated_at: "2026-01-01T00:00:00Z" },
  ],
  ...more,
});
const RANKED = { type: "memory.ranked", ids: ["a"] };

/** Runs `code` inside the engine when it gets SIGUSR2: a fault nobody could send it. */
const onSignal = (code) => ({
  nodeFlags: [
    "--no-warnings",
    `--import=data:text/javascript,${encodeURIComponent(
      `process.on("SIGUSR2", () => { ${code.replaceAll("MARKER", `"${MARKER}"`)} });`,
    )}`,
  ],
});

for (const role of ["run", "memory"]) {
  test(`${role} child: the start line of the contract works, and the end of stdin ends it`, async () => {
    // Exactly section 4, so Node may warn about --allow-net. That goes to stderr.
    const engine = await startEngine(role, { nodeFlags: [] });
    if (role === "run") {
      assert.deepEqual(
        await play(engine, {}, [tools(3), usable]),
        frames("answer 1, step 1, answer 2, done answer 2"),
      );
    } else {
      const peer = await greeted(engine);
      assert.deepEqual(await peer.ask(rankFrame()), RANKED);
    }
    const open = await greeted(engine); // an open connection must not keep it alive
    assert.equal(await engine.stop(), 0);
    await open.rest();
    assert.equal(engine.stdout, "ready\n");
    for (const line of engine.stderr.trim().split("\n").filter(Boolean)) {
      assert.match(
        line,
        /ExperimentalWarning: The flag --allow-net|--trace-warnings/,
      );
    }
  });
}

test("the permission flags hold: the program cannot read or write elsewhere", async () => {
  const code = `
    const fs = process.getBuiltinModule("node:fs");
    const refused = (work) => { try { work(); return false; } catch (error) { return error.code === "ERR_ACCESS_DENIED"; } };
    const all = [
      refused(() => fs.readFileSync("/etc/hosts")),
      refused(() => fs.writeFileSync("/tmp/omega-engine-must-not-exist", "x")),
      refused(() => process.getBuiltinModule("node:child_process").spawnSync("true")),
    ];
    console.log(all.every(Boolean) ? "held" : "open");`;
  const engine = await startEngine("run", onSignal(code));
  engine.child.kill("SIGUSR2");
  await engine.prints("ready\nheld\n");
});

test("hello names the role and the versions that are really installed", async () => {
  const core = readJson(
    "node_modules/@future-agi/omega-core/package.json",
  ).version;
  const memory = readJson(
    "node_modules/@future-agi/omega-memory/package.json",
  ).version;
  const own = readJson("package.json");
  assert.equal(memory, core);
  assert.deepEqual(own.dependencies, {
    "@future-agi/omega-core": core,
    "@future-agi/omega-memory": memory,
  });
  for (const role of ["run", "memory"]) {
    const peer = await (await startEngine(role)).connect();
    assert.deepEqual(await peer.receive(), {
      type: "hello",
      protocol: 1,
      engine: own.version,
      core,
      role,
    });
    peer.close();
  }
});

test("128 runs at once are all served, the most a host opens", async () => {
  const engine = await startEngine("run");
  const all = await Promise.all(
    Array.from({ length: 128 }, () => play(engine, {}, [tools(3), usable])),
  );
  const expected = frames("answer 1, step 1, answer 2, done answer 2");
  for (const asked of all) assert.deepEqual(asked, expected);
});

test("no text of a run is printed: not of a normal one, a wrong one or a broken frame", async () => {
  const engine = await startEngine("run");
  const marked = { note: MARKER, [MARKER]: MARKER };
  await play(engine, { ...marked, run_id: MARKER }, (call) =>
    call === 1 ? tools(2) : invalid,
  );

  const inRun = await greeted(engine);
  await inRun.ask({ ...START, ...marked });
  await inRun.ask({
    type: "model.result",
    call: 1,
    tool_calls: 1,
    empty: false,
    ...marked,
  });
  inRun.send({ type: MARKER, call: 1, ...marked });
  assert.deepEqual(await inRun.rest(), [
    { type: "run.error", code: "bad_frame" },
  ]);

  for (const wrong of [
    encode({ type: MARKER, protocol: 1 }),
    encode({ ...START, protocol: MARKER }),
    encode({ ...START, max_turns: MARKER }),
    encode(Buffer.from(`{"type": "${MARKER}`)),
    encode(Buffer.from(MARKER.repeat(10_000))),
  ]) {
    const peer = await greeted(engine);
    peer.socket.write(wrong);
    assert.ok(!JSON.stringify(await peer.rest()).includes(MARKER));
  }
  assert.equal(await engine.stop(), 0);
  assert.equal(engine.output, "ready\n");
});

test("no text of a memory is printed or sent back", async () => {
  const engine = await startEngine("memory");
  const updated_at = "2026-01-01T00:00:00Z";
  const records = [{ id: "a", text: `${MARKER} the parcel depot`, updated_at }];
  for (const [request, answer] of [
    [rankFrame({ query: `${MARKER} parcel`, records }), RANKED],
    [rankFrame({ query: MARKER, records: [{ text: MARKER }] }), undefined],
    [
      rankFrame({
        query: MARKER,
        records: [{ ...records[0], updated_at: MARKER }],
      }),
      RANKED,
    ],
    [Buffer.from(`{"type": "memory.rank", "query": "${MARKER}`), undefined],
  ]) {
    const peer = await greeted(engine);
    peer.send(request);
    const got = await peer.rest();
    assert.ok(!JSON.stringify(got).includes(MARKER));
    if (answer) assert.deepEqual(got, [answer]);
  }
  assert.equal(await engine.stop(), 0);
  assert.equal(engine.output, "ready\n");
});

test("an error inside the engine is told as internal, without its text", async () => {
  const breakAll =
    "String.prototype.replaceAll = () => { throw new Error(MARKER); }; console.log('broken');";
  const engine = await startEngine("memory", onSignal(breakAll));
  engine.child.kill("SIGUSR2");
  await engine.prints("ready\nbroken\n");
  const peer = await greeted(engine);
  peer.send(rankFrame());
  assert.deepEqual(await peer.rest(), [
    { type: "run.error", code: "internal" },
  ]);
  assert.equal(await engine.stop(), 0);
  assert.equal(engine.output, "ready\nbroken\n");
});

test("an uncaught exception prints crash and ends the process with 70", async () => {
  const engine = await startEngine("run", onSignal("throw new Error(MARKER);"));
  const run = await Run.open(engine, { run_id: MARKER }, [usable]);
  engine.child.kill("SIGUSR2");
  assert.equal(await engine.exit(), 70);
  assert.deepEqual(await run.peer.rest(), []);
  assert.equal(engine.output, "ready\ncrash\n");
});

test("a lost promise prints unhandled, and the open runs go on", async () => {
  const engine = await startEngine(
    "run",
    onSignal("Promise.reject(new Error(MARKER));"),
  );
  const run = await Run.open(engine, {}, [tools(2), usable]);
  await run.advance();
  engine.child.kill("SIGUSR2");
  await engine.prints("ready\nunhandled\n");
  assert.deepEqual(
    await run.toEnd(),
    frames("answer 1, step 1, answer 2, done answer 2"),
  );
  assert.equal(await engine.stop(), 0);
  assert.equal(engine.output, "ready\nunhandled\n");
});

test("wrong arguments end it with 70, and it does not repeat them", async () => {
  for (const args of [
    ["--role", MARKER],
    ["--socket", ""],
    ["--role", "toString"],
    [`--${MARKER}`],
  ]) {
    const engine = launch("run", { args });
    assert.equal(await engine.exit(), 70, args.join(" "));
    assert.equal(engine.output, "crash\n", args.join(" "));
  }
});

test(
  "the bundle comes with the notices of the code in it",
  { skip: !BUNDLE },
  () => {
    const notices = readFileSync(
      join(BUNDLE, "../THIRD-PARTY-NOTICES.txt"),
      "utf8",
    );
    assert.match(notices, /@future-agi\/omega-core 1\.17\.2/);
    assert.match(notices, /@future-agi\/omega-memory 1\.17\.2/);
    assert.equal(
      notices.split("TERMS AND CONDITIONS FOR USE, REPRODUCTION").length,
      3,
    );
    assert.match(notices, /Copyright \(c\) LangChain, Inc\./);
    assert.match(notices, /Permission is hereby granted, free of charge/);
  },
);
