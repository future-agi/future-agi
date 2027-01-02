# Omega engine

A small Node program that lets [Omega](https://github.com/future-agi/omega) choose the next step
of an agent run. The Python host starts it as a child process and talks to it over a Unix socket.
The host keeps the prompts, tools, keys and every rule. When this process is lost, the host goes on
without it.

There are two roles, each in a process of its own:

| Role     | What it gets                                                                            | What it answers                                                |
| -------- | --------------------------------------------------------------------------------------- | -------------------------------------------------------------- |
| `run`    | counts and flags: "reply 4 has 3 tool calls". Never any text of a customer              | "run them", "call the model again", "ask for the final answer" |
| `memory` | one question and up to 1,000 memories **with their text**, of one workspace per request | the IDs of the memories that fit, best first                   |

The memory child keeps that text in memory for the one request. It does not write or print it, and
sends only IDs back.

The ranking matches words, not meaning. On 30 questions in other words than the memory they need,
the needed one of 131 memories was among the first 20 in 60 of 150 tries (40%). The newest 20 held it
in 16 (11%). `test/ranking.test.mjs` measures this again.

## Start

```sh
node --max-old-space-size=256 --no-warnings \
  --permission --allow-net \
  --allow-fs-read=<folder of engine.mjs> --allow-fs-write=<socket folder> \
  engine.mjs --role run|memory --socket <socket folder>/s
```

- The host makes a new folder with mode 0700 for each process.
- The permission flags block other files and child processes. They do not block the network: Node
  needs `--allow-net` for a Unix socket too.
- `--no-warnings` keeps Node from printing a warning about `--allow-net` at every start.
- The program prints `ready` when it can be connected to, `crash` before it ends with exit code 70
  after an uncaught exception, and `unhandled` when a promise was lost. It prints nothing else.
- It ends when its stdin closes, so stdin must stay open. A shell gives a command with `&` an empty
  stdin, and then it ends at once.

## Frames

A frame is 4 bytes with a big-endian length and then one JSON object in UTF-8. The limits count the
object without the 4 bytes: 64 KiB for the run child, 1 MiB for the memory child, and 512 KiB for a
ranking. A question may have 4,000 characters (Unicode code points, as Python counts them).

A frame that is broken or too large closes the connection. A frame that is well formed but wrong gets
`run.error` with a code. Closing the connection cancels the run.

## Build and test

Node 26, `@future-agi/omega-core` and `@future-agi/omega-memory` 1.17.2.

```sh
npm ci --ignore-scripts
node --test test/*.test.mjs
node build.mjs
OMEGA_ENGINE_BUNDLE=dist/engine.mjs node --test test/*.test.mjs
```

The build writes `dist/engine.mjs`, which needs no `node_modules`, and `dist/THIRD-PARTY-NOTICES.txt`.
Ship both files together. Neither is committed.

Before an upgrade of Omega, `test/random.test.mjs` must pass: 3,500 random runs that must ask for
exactly what the Python loop asks for. After it, change `CORE_VERSION` in `src/server.mjs`.
