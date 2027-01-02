import { once } from "node:events";
import net from "node:net";
import { parseArgs } from "node:util";
import { Connection, ProtocolError } from "./frame.mjs";
import { rankRequest } from "./memory.mjs";
import { runRequest } from "./run.mjs";

const PROTOCOL = 1;
// The bundle cannot read a package.json. A test compares both with theirs.
const ENGINE_VERSION = "1.0.0";
const CORE_VERSION = "1.17.2";

const OPENING_FRAME = { run: "run.start", memory: "memory.rank" };

async function serve(socket, role) {
  const conn = new Connection(socket, role);
  try {
    conn.send({
      type: "hello",
      protocol: PROTOCOL,
      engine: ENGINE_VERSION,
      core: CORE_VERSION,
      role,
    });
    const opening = await conn.receive();
    if (opening.type !== OPENING_FRAME[role] || opening.protocol !== PROTOCOL) {
      throw new ProtocolError("unsupported_protocol");
    }
    if (role === "run") {
      await runRequest(conn, opening);
    } else {
      const ids = await rankRequest(opening, conn.size);
      conn.send({ type: "memory.ranked", ids });
    }
  } catch (error) {
    // A closed socket is how the host cancels, so there is nobody to tell.
    if (conn.closed) return;
    const code = error instanceof ProtocolError ? error.code : "internal";
    conn.send({ type: "run.error", code });
  } finally {
    conn.end();
  }
}

/*
 * This process prints three words and nothing else, because an error text can hold what a
 * customer wrote.
 *
 * After an uncaught exception nothing is known about the process, so it ends, and the host
 * goes on without it. A lost promise is different. Each run has its own runtime, connection
 * and variables, so it belongs to one run, and the host gives up on that run after a time
 * limit. To end the process would take the engine from up to 127 healthy runs.
 */
function printOnlyFixedWords() {
  process.on("uncaughtException", () => {
    console.log("crash");
    process.exit(70);
  });
  process.on("unhandledRejection", () => console.log("unhandled"));
}

export async function main() {
  printOnlyFixedWords();
  const { role, socket } = parseArgs({
    options: { role: { type: "string" }, socket: { type: "string" } },
  }).values;
  if (!Object.hasOwn(OPENING_FRAME, role) || !socket) {
    throw new Error("wrong arguments");
  }

  // The host makes a new folder for each process, so no old socket can be in the way.
  const server = net.createServer((connection) => serve(connection, role));
  server.listen({ path: socket, backlog: 511 });
  await once(server, "listening");
  console.log("ready");
  // The host holds the other end of stdin. When it is gone, so is the host.
  process.stdin.on("end", () => process.exit(0)).resume();
}
