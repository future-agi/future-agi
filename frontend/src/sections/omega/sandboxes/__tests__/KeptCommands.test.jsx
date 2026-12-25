import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { createSandboxesApi } from "../api/sandboxesApi";
import RunTab from "../detail/RunTab";
import { CAPS, renderSandboxes, sandboxView } from "./helpers";

// Without this the panel asks whatever runs on this machine.
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));

const sandbox = sandboxView();
const START = Date.now() - 60_000;
const json = (body, status = 200, headers = {}) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
const refused = (status, code, detail, headers) =>
  json(
    { error: { code, message: `refused: ${code}`, detail } },
    status,
    headers,
  );
/** The answer in front of a server that doesn't pass a route on. */
const notPassedOn = () => json({ error: "route_not_in_manifest" }, 403);

/**
 * A server that keeps commands: `asked` has every request, `commands` its
 * records, `readers` the connections that read an output now.
 */
let server;
function newServer(overrides = {}) {
  const it = {
    asked: [],
    commands: [],
    readers: [],
    streamed: [],
    refuseStart: null,
    refuseList: null,
    refuseRead: null,
    keeps: true,
    ...overrides,
  };
  const encoder = new TextEncoder();
  const send = (reader, name, data, id) =>
    reader.enqueue(
      encoder.encode(
        `${id === undefined ? "" : `id: ${id}\n`}event: ${name}\ndata: ${JSON.stringify(data)}\n\n`,
      ),
    );
  const events = (open) =>
    new Response(new ReadableStream({ start: open }), {
      status: 200,
      headers: { "Content-Type": "text/event-stream" },
    });
  const sendFrom = (reader, command, from) => {
    let offset = 0;
    command.printed.forEach((data) => {
      if (offset + data.length > from)
        send(reader, "stdout", { data, offset }, offset + data.length);
      offset += data.length;
    });
  };
  it.add = (command, extra = {}) => {
    const record = {
      execId: `exec_${it.commands.length + 1}`,
      command,
      cwd: "",
      timeoutSeconds: 60,
      state: "running",
      reason: null,
      startedAt: new Date(START + it.commands.length * 1000).toISOString(),
      printed: [],
      ...extra,
    };
    it.commands.unshift(record);
    return record;
  };
  it.print = (command, data) => {
    const offset = command.printed.join("").length;
    command.printed.push(data);
    it.readers
      .filter((one) => one.command === command)
      .forEach(({ reader }) =>
        send(reader, "stdout", { data, offset }, offset + data.length),
      );
  };
  it.end = (command, extra = {}) => {
    Object.assign(
      command,
      { state: "exited", reason: "exited", exitCode: 0, durationMs: 1200 },
      extra,
    );
    it.readers
      .filter((one) => one.command === command)
      .forEach(({ reader }) => {
        send(reader, "exit", command);
        reader.close();
      });
    it.readers = it.readers.filter((one) => one.command !== command);
  };
  it.cut = () => {
    it.readers.forEach(({ reader }) => reader.error(new Error("cut")));
    it.readers = [];
  };
  it.fetch = async (url, { method, headers, body, signal }) => {
    const { pathname } = new URL(url, "http://localhost");
    const path = pathname.split(`${sandbox.id}/`)[1];
    const input = body ? JSON.parse(body) : undefined;
    it.asked.push({ method, path, input, from: headers["Last-Event-ID"] });
    if (path === "processes")
      return it.refuseList?.() ?? json({ processes: it.commands });
    if (path === "exec" && input.detached) {
      const answer = it.refuseStart?.();
      if (answer) return answer;
      const { execId } = it.add(input.command);
      return json({ execId, sandboxId: sandbox.id }, 202);
    }
    if (path === "exec")
      return events((reader) => {
        send(reader, "started", { execId: "exec_streamed" });
        it.streamed.push(reader);
      });
    const command = it.commands.find(({ execId }) => path.includes(execId));
    if (path.endsWith("/cancel")) {
      it.end(command, { cancelled: true, reason: "signal", exitCode: null });
      return json({ cancelled: true }, 202);
    }
    const refusal = it.refuseRead?.();
    if (refusal) return refusal;
    return events((reader) => {
      const from = Number(headers["Last-Event-ID"] ?? 0);
      send(reader, "replay", { execId: command.execId, from });
      sendFrom(reader, command, from);
      if (command.state !== "running") {
        send(reader, "exit", command);
        reader.close();
        return;
      }
      const own = { command, reader };
      it.readers.push(own);
      signal?.addEventListener("abort", () => {
        it.readers = it.readers.filter((one) => one !== own);
      });
    });
  };
  return it;
}

function page(changed = {}) {
  const { omegaJson, omegaFetch } = createOmegaClient({
    mintAssertion: async () => ({
      token: "omega_delegate_test",
      expiresAt: Date.now() + 45_000,
    }),
    fetchImpl: server.fetch,
  });
  const api = createSandboxesApi({ omegaJson, omegaFetch });
  return renderSandboxes(<RunTab sandbox={{ ...sandbox, ...changed }} />, {
    api: {
      ...api,
      list: async () => ({
        sandboxes: [],
        caps: server.keeps ? { ...CAPS, backgroundCommands: true } : CAPS,
      }),
      listFiles: async () => ({ entries: [] }),
    },
  });
}

const soon = (run = () => {}) =>
  act(async () => {
    run();
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
  });
const run = async (command) => {
  fireEvent.change(screen.getByTestId("run-command"), {
    target: { value: command },
  });
  await soon(() => fireEvent.click(screen.getByTestId("run-submit")));
};
const sent = (method, path) =>
  server.asked.filter((one) => one.method === method && one.path === path);
const output = () => screen.getByTestId("run-output").textContent;
const asksBeforeLeaving = () =>
  !fireEvent(window, new Event("beforeunload", { cancelable: true }));

beforeEach(() => {
  server = newServer();
});
afterEach(() => vi.useRealTimers());

describe("a command where the server keeps commands", () => {
  it("goes on when the page is left, and is found again with all it printed", async () => {
    const first = page();
    await soon();
    await run("make all");
    const [command] = server.commands;
    await soon(() => server.print(command, "step 1\n"));
    expect(output()).toBe("step 1\n");
    expect(screen.getByTestId("run-leave-note")).toHaveTextContent(
      "You can close this page: the command goes on, and you find it here again.",
    );
    expect(asksBeforeLeaving()).toBe(false);

    first.unmount();
    await soon();
    expect(server.readers).toEqual([]);
    expect(command.state).toBe("running");
    expect(server.asked.some(({ path }) => path.endsWith("/cancel"))).toBe(
      false,
    );
    server.print(command, "step 2\n");

    page();
    await waitFor(() => expect(output()).toBe("step 1\nstep 2\n"));
    expect(screen.getByTestId("run-header")).toHaveTextContent("$ make all");
    await soon(() => server.print(command, "step 3\n"));
    await soon(() => server.end(command));
    expect(output()).toBe("step 1\nstep 2\nstep 3\n");
    expect(screen.getByTestId("run-status")).toHaveTextContent("exit 0");
    expect(sent("POST", "exec")).toHaveLength(1);
  });

  it("goes on after the last byte when the connection breaks", async () => {
    page();
    await soon();
    await run("make all");
    const [command] = server.commands;
    await soon(() => server.print(command, "step 1\n"));
    await soon(() => server.cut());
    expect(screen.getByTestId("run-status")).toHaveTextContent(
      "Connection lost, trying again…",
    );
    server.print(command, "step 2\n");
    // The browser says that it is online again: the page doesn't wait longer.
    await soon(() => window.dispatchEvent(new Event("online")));
    expect(output()).toBe("step 1\nstep 2\n");
    expect(screen.getByTestId("run-status")).toHaveTextContent("Running…");
    const reads = sent("GET", "processes/exec_1/logs");
    expect(reads.map(({ from }) => from)).toEqual([undefined, "7"]);
    await soon(() => server.end(command, { exitCode: 2 }));
    expect(screen.getByTestId("run-status")).toHaveTextContent("exit 2");
  });

  it.each([
    ["the runner", (command) => run(command), output],
    [
      "the terminal",
      async (command) => {
        const line = screen.getByTestId("terminal-input");
        fireEvent.change(line, { target: { value: command } });
        await soon(() => fireEvent.keyDown(line, { key: "Enter" }));
      },
      () => screen.getByTestId("terminal-output").textContent,
    ],
  ])(
    "comes back by itself when the line is dead without a word: %s",
    async (_where, start, shown) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const wait = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));
      page();
      await wait(100);
      await start("make all");
      const [command] = server.commands;
      await soon(() => server.print(command, "step 1\n"));
      // Nobody hears the server any more, and no error comes either.
      server.readers = [];
      server.print(command, "step 2\n");
      await wait(19_000);
      const reads = () => sent("GET", "processes/exec_1/logs");
      expect(reads()).toHaveLength(1);
      await wait(15_000);
      expect(reads().map(({ from }) => from)).toEqual([undefined, "7"]);
      expect(shown()).toContain("step 1\nstep 2\n");
      await soon(() => server.end(command));
      expect(sent("POST", "exec")).toHaveLength(1);
    },
  );

  it("is stopped with Cancel", async () => {
    page();
    await soon();
    await run("sleep 100");
    await soon(() => fireEvent.click(screen.getByTestId("run-cancel")));
    expect(sent("POST", "exec/exec_1/cancel")).toHaveLength(1);
    expect(screen.getByTestId("run-status")).toHaveTextContent("Cancelled");
  });

  it("waits when the person reads too many outputs already, and goes on after the last byte", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const wait = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));
    page();
    await wait(100);
    await run("make all");
    const [command] = server.commands;
    await soon(() => server.print(command, "step 1\n"));
    server.refuseRead = () =>
      refused(429, "rate_limited", undefined, { "Retry-After": "7" });
    await soon(() => server.cut());
    await wait(1200);
    const reads = () => sent("GET", "processes/exec_1/logs");
    expect(reads()).toHaveLength(2);
    expect(screen.getByTestId("run-status")).toHaveTextContent(
      "Too many outputs are open, trying again…",
    );
    expect(screen.getByTestId("run-cancel")).toBeEnabled();
    await wait(5000);
    expect(reads()).toHaveLength(2);
    server.refuseRead = null;
    server.print(command, "step 2\n");
    await wait(3000);
    expect(reads().map(({ from }) => from)).toEqual([undefined, "7", "7"]);
    expect(output()).toBe("step 1\nstep 2\n");
    expect(screen.getByTestId("run-status")).toHaveTextContent("Running…");
  });

  it("keeps Cancel and lists the command when its output can't be read any more", async () => {
    page();
    await soon();
    await run("make all");
    const [command] = server.commands;
    await soon(() => server.print(command, "step 1\n"));
    server.refuseRead = notPassedOn;
    await soon(() => server.cut());
    await soon(() => window.dispatchEvent(new Event("online")));
    expect(screen.getByTestId("run-status")).toHaveTextContent(
      "Output can't be read",
    );
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "The output of this command can't be read now. The command may still run: Cancel stops it.",
    );
    // What came is still there, and the next command can be started.
    expect(output()).toBe("step 1\n");
    expect(screen.getByTestId("run-submit")).toBeInTheDocument();
    expect(await screen.findByTestId("kept-command")).toHaveTextContent(
      "$ make all",
    );

    server.refuseRead = null;
    server.print(command, "step 2\n");
    await soon(() => fireEvent.click(screen.getByTestId("kept-command-open")));
    expect(output()).toBe("step 1\nstep 2\n");
    expect(screen.queryByTestId("run-submit")).toBeNull();
    expect(screen.queryByTestId("run-error")).toBeNull();
  });

  it.each([
    [
      "stopped",
      () => {},
      "Cancelled",
      "This command was stopped. Its output can't be read now.",
    ],
    [
      "ended by itself",
      () => {
        const { fetch } = server;
        server.fetch = (url, init) =>
          url.endsWith("/cancel")
            ? Promise.resolve(refused(404, "not_found"))
            : fetch(url, init);
      },
      "Ended",
      "This command does not run any more. Its output can't be read now.",
    ],
  ])(
    "says after Cancel that a command it can't read has %s",
    async (_how, prepare, status, words) => {
      server.refuseRead = notPassedOn;
      prepare();
      page();
      await soon();
      await run("make all");
      expect(screen.getByTestId("run-status")).toHaveTextContent(
        "Output can't be read",
      );
      await soon(() => fireEvent.click(screen.getByTestId("run-cancel")));
      expect(screen.getByTestId("run-status")).toHaveTextContent(status);
      expect(screen.getByTestId("run-error")).toHaveTextContent(words);
      expect(screen.queryByTestId("run-cancel")).toBeNull();
    },
  );

  it("sends a person from the terminal to the list when a line can't be read", async () => {
    server.refuseRead = notPassedOn;
    page();
    await soon();
    const line = screen.getByTestId("terminal-input");
    fireEvent.change(line, { target: { value: "make all" } });
    await soon(() => fireEvent.keyDown(line, { key: "Enter" }));
    expect(screen.getByTestId("terminal-output")).toHaveTextContent(
      "The output of this line can't be read now. It may still run: it is in the list of commands below.",
    );
    expect(await screen.findByTestId("kept-commands")).toHaveTextContent(
      "Commands kept here: the last 100, for up to 24 hours",
    );
  });

  it("shows the output of earlier commands, and how each ended", async () => {
    server.add("old build", {
      state: "exited",
      reason: "exited",
      exitCode: 3,
      durationMs: 2000,
      printed: ["it failed\n"],
    });
    server.add("backup", { state: "lost", reason: "lost", exitCode: null });
    page();
    const [lost, old] = await screen.findAllByTestId("kept-command");
    expect(lost).toHaveTextContent("$ backup");
    expect(lost).toHaveTextContent("End not known");
    expect(old).toHaveTextContent("exit 3 · 2 s");
    // Nothing runs, so nothing is opened by itself.
    expect(screen.queryByTestId("run-output")).toBeNull();

    await soon(() => fireEvent.click(within(old).getByRole("button")));
    expect(output()).toBe("it failed\n");
    expect(screen.getByTestId("run-status")).toHaveTextContent("exit 3");
    expect(screen.getAllByTestId("kept-command")).toHaveLength(1);
    await soon(() =>
      fireEvent.click(
        screen.getByRole("button", { name: "Show the output of backup" }),
      ),
    );
    expect(screen.getByTestId("run-end-note")).toHaveTextContent(
      "The server restarted while this command ran",
    );
  });

  it("can look at another command while one runs", async () => {
    server.add("old build", {
      state: "exited",
      reason: "exited",
      exitCode: 0,
      printed: ["fine\n"],
    });
    page();
    await screen.findByTestId("kept-command");
    await run("make all");
    const [command] = server.commands;
    await soon(() => server.print(command, "step 1\n"));
    await soon(() =>
      fireEvent.click(
        screen.getByRole("button", { name: "Show the output of old build" }),
      ),
    );
    expect(output()).toBe("fine\n");
    expect(command.state).toBe("running");
    await soon(() =>
      fireEvent.click(
        screen.getByRole("button", { name: "Show the output of make all" }),
      ),
    );
    expect(output()).toBe("step 1\n");
    expect(screen.getByTestId("run-status")).toHaveTextContent("Running…");
  });

  it("says when nobody knows whether it started, and lists it if it did", async () => {
    page();
    await soon();
    server.refuseStart = () => {
      server.add("make all");
      throw new TypeError("Failed to fetch");
    };
    await run("make all");
    expect(await screen.findByTestId("run-error")).toHaveTextContent(
      "No answer came, so it is not known whether the command started.",
    );
    expect(await screen.findByTestId("kept-command")).toHaveTextContent(
      "$ make all",
    );
    expect(sent("POST", "exec")).toHaveLength(1);
  });

  it("keeps a line of the terminal too", async () => {
    const { unmount } = page();
    await soon();
    const line = screen.getByTestId("terminal-input");
    fireEvent.change(line, { target: { value: "make all" } });
    await soon(() => fireEvent.keyDown(line, { key: "Enter" }));
    const [command] = server.commands;
    expect(command.command).toBe("make all");
    await soon(() => server.print(command, "step 1\n"));
    expect(asksBeforeLeaving()).toBe(false);
    unmount();
    await soon();
    page();
    await waitFor(() => expect(output()).toBe("step 1\n"));
  });
});

it.each([{ readOnly: true }, { state: "destroyed" }])(
  "asks for no commands of a sandbox that takes none: %o",
  async (changed) => {
    page(changed);
    await soon();
    expect(sent("GET", "processes")).toEqual([]);
  },
);

describe("a command where the server keeps none", () => {
  const streams = async () => {
    await soon(() => server.streamed[0]);
    expect(server.streamed).toHaveLength(1);
    expect(screen.getByTestId("run-leave-note")).toHaveTextContent(
      "Keep this page open: the command stops when you leave it.",
    );
    expect(asksBeforeLeaving()).toBe(true);
  };

  it("is streamed, and the server is asked for nothing that it doesn't have", async () => {
    server.keeps = false;
    page();
    await soon();
    await run("make all");
    await streams();
    expect(sent("POST", "exec").map(({ input }) => input.detached)).toEqual([
      undefined,
    ]);
    expect(sent("GET", "processes")).toEqual([]);
    expect(screen.queryByTestId("kept-commands")).toBeNull();
  });

  it.each([
    ["the runner", (command) => run(command)],
    [
      "the terminal",
      async (command) => {
        const line = screen.getByTestId("terminal-input");
        fireEvent.change(line, { target: { value: command } });
        await soon(() => fireEvent.keyDown(line, { key: "Enter" }));
      },
    ],
  ])(
    "is streamed where the list of commands is refused, without which it couldn't be found again: %s",
    async (_where, start) => {
      server.refuseList = notPassedOn;
      page();
      await waitFor(() => expect(sent("GET", "processes")).toHaveLength(1));
      await soon();
      await start("make all");
      await soon(() => server.streamed[0]);
      expect(server.streamed).toHaveLength(1);
      expect(sent("POST", "exec").map(({ input }) => input.detached)).toEqual([
        undefined,
      ]);
      expect(asksBeforeLeaving()).toBe(true);
    },
  );

  it("is streamed when the start is refused after all", async () => {
    server.refuseStart = () =>
      refused(400, "validation", {
        field: "detached",
        reason: "not_delegated",
      });
    page();
    await soon();
    await run("make all");
    await streams();
  });

  it("is streamed while there is no room for its output, and kept the next time", async () => {
    server.refuseStart = () => refused(507, "insufficient_storage");
    page();
    await soon();
    await run("make all");
    await streams();
    await soon(() => {
      server.streamed[0].enqueue(
        new TextEncoder().encode('event: exit\ndata: {"exitCode":0}\n\n'),
      );
      server.streamed[0].close();
    });
    server.refuseStart = null;
    await run("make again");
    expect(server.commands[0].command).toBe("make again");
  });
});
