// Starts the real program and talks to it over its real socket. Every wait has a limit, so
// an engine that hangs or dies fails a test and never stops the suite.
import { execFileSync, spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import net from "node:net";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { after } from "node:test";
import { fileURLToPath } from "node:url";

export const ROOT = fileURLToPath(new URL("../../", import.meta.url));
export const BUNDLE =
  process.env.OMEGA_ENGINE_BUNDLE && resolve(process.env.OMEGA_ENGINE_BUNDLE);
const PROGRAM = BUNDLE || join(ROOT, "engine.mjs");

const START_MS = 60_000;
const EXIT_MS = 30_000;
const ANSWER_MS = 20_000;

const engines = new Set();
after(() => {
  for (const engine of engines) engine.remove();
});

export function within(promise, what, ms = ANSWER_MS) {
  let timer;
  const late = new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(new Error(`no ${what} within ${ms} ms`)),
      ms,
    );
  });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

/** The start line of the design contract, section 4. */
function startLine(role, folder) {
  return [
    "--max-old-space-size=256",
    "--permission",
    "--allow-net",
    `--allow-fs-read=${dirname(PROGRAM)}`,
    `--allow-fs-write=${folder}`,
    PROGRAM,
    "--role",
    role,
    "--socket",
    join(folder, "s"),
  ];
}

class Engine {
  constructor(role, { nodeFlags, args }) {
    this.folder = mkdtempSync(join(tmpdir(), "oe-"));
    this.socketPath = join(this.folder, "s");
    this.stdout = "";
    this.stderr = "";
    engines.add(this);
    const line = startLine(role, this.folder);
    this.child = spawn(process.execPath, [...nodeFlags, ...line, ...args], {
      env: { PATH: process.env.PATH },
    });
    const ended = Promise.withResolvers();
    this.ended = ended.promise;
    this.said = new Set();
    for (const name of ["stdout", "stderr"]) {
      this.child[name].setEncoding("utf8").on("data", (text) => {
        this[name] += text;
        for (const listener of this.said) listener();
      });
    }
    // `close` comes after the last output, `exit` may come before it.
    this.child.once("close", (code, signal) => ended.resolve(signal ?? code));
  }

  /** Wait until it has printed exactly this text to stdout. */
  async prints(text, ms) {
    const seen = Promise.withResolvers();
    const look = () => this.stdout === text && seen.resolve();
    this.said.add(look);
    look();
    const gone = this.ended.then((code) => {
      if (this.stdout !== text)
        throw new Error(`ended with ${code}: ${this.output}`);
    });
    await within(Promise.race([seen.promise, gone]), JSON.stringify(text), ms);
    this.said.delete(look);
  }

  get output() {
    return this.stdout + this.stderr;
  }

  async connect() {
    const socket = net.connect(this.socketPath);
    const open = Promise.withResolvers();
    socket.once("connect", open.resolve).once("error", open.reject);
    await within(open.promise, "connection");
    return new Peer(socket);
  }

  /** Wait until it has ended; resolves with the exit code. */
  exit() {
    return within(this.ended, "exit", EXIT_MS);
  }

  /** Close stdin, as the host does. */
  stop() {
    this.child.stdin.end();
    return this.exit();
  }

  /** Resident memory now, in MB. */
  residentMb() {
    const args = ["-o", "rss=", "-p", String(this.child.pid)];
    return Math.round(
      Number(execFileSync("ps", args, { encoding: "utf8" })) / 1024,
    );
  }

  remove() {
    this.child.kill("SIGKILL");
    rmSync(this.folder, { recursive: true, force: true });
    engines.delete(this);
  }
}

/** Starts it, ready or not. Without Node's own warnings, as the host does: then every
 * line of output is the engine's. */
export const launch = (role, options) =>
  new Engine(role, {
    nodeFlags: ["--no-warnings"],
    args: [],
    ...options,
  });

export async function startEngine(role, options) {
  const begin = performance.now();
  const engine = launch(role, options);
  await engine.prints("ready\n", START_MS);
  engine.startMs = Math.round(performance.now() - begin);
  return engine;
}

export function encode(value) {
  const body = Buffer.isBuffer(value)
    ? value
    : Buffer.from(JSON.stringify(value));
  const header = Buffer.alloc(4);
  header.writeUInt32BE(body.length);
  return Buffer.concat([header, body]);
}

export class Peer {
  #bytes = Buffer.alloc(0);
  #frames = [];
  #waiting = [];
  #ended = Promise.withResolvers();

  constructor(socket) {
    this.socket = socket;
    this.isClosed = false;
    socket.on("error", () => {});
    socket.on("close", () => {
      this.isClosed = true;
      this.#ended.resolve();
      for (const waiting of this.#waiting)
        waiting.reject(new Error("the engine closed"));
    });
    socket.on("data", (chunk) => {
      this.#bytes = Buffer.concat([this.#bytes, chunk]);
      while (this.#bytes.length >= 4) {
        const end = 4 + this.#bytes.readUInt32BE(0);
        if (this.#bytes.length < end) return;
        const frame = JSON.parse(this.#bytes.subarray(4, end));
        this.#bytes = this.#bytes.subarray(end);
        if (this.#waiting.length) this.#waiting.shift().resolve(frame);
        else this.#frames.push(frame);
      }
    });
  }

  send(value) {
    this.socket.write(encode(value));
  }

  async receive() {
    if (this.#frames.length) return this.#frames.shift();
    if (this.isClosed) throw new Error("the engine closed");
    const waiting = Promise.withResolvers();
    this.#waiting.push(waiting);
    return within(waiting.promise, "frame");
  }

  async ask(value) {
    this.send(value);
    return this.receive();
  }

  /** Every frame that comes before the engine closes the connection. */
  async rest() {
    await within(this.#ended.promise, "end of the connection");
    return this.#frames.splice(0);
  }

  close() {
    this.socket.destroy();
  }
}

/** A connection that has read its `hello`. */
export async function greeted(engine) {
  const peer = await engine.connect();
  const hello = await peer.receive();
  if (hello.type !== "hello") throw new Error(`${hello.type} instead of hello`);
  return peer;
}
