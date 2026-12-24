import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createSandboxesApi } from "../api/sandboxesApi";
import CodeInterpreterPanel from "../detail/CodeInterpreterPanel";
import { CAPS, renderSandboxes, sandboxView } from "./helpers";

const encoder = new TextEncoder();
const settle = () =>
  act(async () => {
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
  });

/** The real client on a connection that the test feeds and cuts. */
function connection({ cancel = async () => ({}) } = {}) {
  const calls = [];
  const omegaJson = vi.fn(cancel);
  const omegaFetch = vi.fn(async (path, options) => {
    let stream;
    const body = new ReadableStream({
      start(controller) {
        stream = controller;
      },
    });
    // A browser ends the body of a call that is given up.
    options.signal?.addEventListener("abort", () =>
      stream.error(new DOMException("Aborted", "AbortError")),
    );
    const write = async (text) => {
      stream.enqueue(encoder.encode(text));
      await settle();
    };
    calls.push({
      path,
      json: options.json,
      /** One event, which can arrive in several pieces. */
      send: async (event, data, pieces = 1) => {
        const text = `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
        const size = Math.ceil(text.length / pieces);
        for (let at = 0; at < text.length; at += size)
          // eslint-disable-next-line no-await-in-loop
          await write(text.slice(at, at + size));
      },
      /** What the server sends when there is nothing else to say. */
      keepAlive: (times = 1) => write(": keep-alive\n\n".repeat(times)),
      cut: async () => {
        stream.error(new TypeError("network error"));
        await settle();
      },
    });
    return { ok: true, response: new Response(body) };
  });
  return { api: createSandboxesApi({ omegaFetch, omegaJson }), calls };
}

async function runCell(language, code) {
  if (language !== "Python 3") {
    fireEvent.mouseDown(screen.getByLabelText("Runtime"));
    fireEvent.click(await screen.findByRole("option", { name: language }));
  }
  fireEvent.change(screen.getByLabelText("Code interpreter cell"), {
    target: { value: code },
  });
  fireEvent.click(screen.getByTestId("code-interpreter-run"));
  await settle();
}

describe("a cell whose connection is lost", () => {
  it("is over after a restart of Python, also when nothing says so", async () => {
    const { api, calls } = connection();
    renderSandboxes(
      <CodeInterpreterPanel sandbox={sandboxView()} caps={CAPS} />,
      { api },
    );
    await runCell("Python 3", "train()");
    await calls[0].send("started", { execId: "exec_1" });
    fireEvent.click(screen.getByTestId("code-interpreter-restart"));
    const later = vi.spyOn(globalThis, "setTimeout");
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Restart Python",
      }),
    );
    await screen.findByTestId("code-interpreter-restarted");
    const [end] = later.mock.calls.find(([, ms]) => ms === 3000);
    later.mockRestore();
    expect(screen.getByTestId("code-cell-status")).toHaveTextContent("Running");
    act(() => end());
    await waitFor(() =>
      expect(screen.getByTestId("code-cell-status")).toHaveTextContent(
        "no exit status",
      ),
    );
    expect(screen.getByTestId("code-cell-note")).toHaveTextContent(
      "The cell does not run any more, but how it ended did not arrive here.",
    );
    expect(screen.getByTestId("code-interpreter-run")).toBeEnabled();
  });

  it.each(["Python 3", "Bash"])(
    "%s: keeps its output, says why, and does not offer to run it again",
    async (language) => {
      const { api, calls } = connection();
      renderSandboxes(
        <CodeInterpreterPanel sandbox={sandboxView()} caps={CAPS} />,
        { api },
      );
      await runCell(language, "order");
      await calls[0].send("started", { execId: "exec_1" });
      await calls[0].send("stdout", { data: "order sent\n" });
      fireEvent.change(screen.getByLabelText("Code interpreter cell"), {
        target: { value: "the next cell" },
      });
      await calls[0].cut();
      await waitFor(() =>
        expect(screen.getByTestId("code-cell-status")).toHaveTextContent(
          "no exit status",
        ),
      );
      expect(screen.getByTestId("code-cell-stdout")).toHaveTextContent(
        "order sent",
      );
      expect(screen.getByTestId("code-cell-source")).toHaveTextContent("order");
      expect(screen.getByTestId("code-cell-note")).toHaveTextContent(
        /may still be running/,
      );
      expect(screen.queryByTestId("code-interpreter-error")).toBeNull();
      expect(screen.queryByText("Try again")).toBeNull();
      expect(calls).toHaveLength(1);
    },
  );

  it.each([
    ["Python 3", "end"],
    ["Bash", "exit"],
  ])(
    "%s: keeps the end that came before the connection broke",
    async (language, name) => {
      const { api, calls } = connection();
      renderSandboxes(
        <CodeInterpreterPanel sandbox={sandboxView()} caps={CAPS} />,
        { api },
      );
      await runCell(language, "echo 1");
      await calls[0].send("started", { execId: "exec_1" });
      await calls[0].send("stdout", { data: "1\n" });
      await calls[0].send(name, { exitCode: 0, executionCount: 4 });
      await calls[0].cut();
      await waitFor(() =>
        expect(screen.getByTestId("code-cell-status")).toHaveTextContent(
          "exit 0",
        ),
      );
      expect(screen.queryByTestId("code-cell-note")).toBeNull();
    },
  );
});

describe("a connection that goes silent without closing", () => {
  afterEach(() => vi.useRealTimers());
  const pass = (seconds) =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(seconds * 1000);
    });
  const status = () => screen.getByTestId("code-cell-status");
  async function newCell(language, options) {
    vi.useFakeTimers({
      shouldAdvanceTime: true,
      toFake: [
        "setTimeout",
        "clearTimeout",
        "setInterval",
        "clearInterval",
        "Date",
        "performance",
      ],
    });
    const { api, calls } = connection(options);
    renderSandboxes(
      <CodeInterpreterPanel sandbox={sandboxView()} caps={CAPS} />,
      { api },
    );
    await runCell(language, "train()");
    return calls[0];
  }
  async function quietCell(language, options) {
    const cell = await newCell(language, options);
    await cell.send("started", { execId: "exec_1" });
    await cell.send("stdout", { data: "epoch 1\n" });
    return cell;
  }
  const pressStop = async () => {
    fireEvent.click(screen.getByTestId("code-cell-stop"));
    await settle();
  };

  it.each(["Python 3", "Bash"])(
    "%s: is given up, and the next cell can run",
    async (language) => {
      const cell = await quietCell(language);
      await cell.keepAlive();
      await cell.keepAlive();
      await pass(60);
      expect(screen.getByTestId("code-cell-status")).toHaveTextContent(
        "no exit status",
      );
      // The only line: how long the page waited says nothing about the limit.
      expect(screen.getByTestId("code-cell-note")).toHaveTextContent(
        /connection to the sandbox was lost.*The code may still run/,
      );
      expect(screen.getByTestId("code-cell-stdout")).toHaveTextContent(
        "epoch 1",
      );
      expect(screen.getByTestId("code-interpreter-run")).toBeEnabled();
    },
  );

  it("is not taken for one while signs of life come", async () => {
    const cell = await quietCell("Python 3");
    for (let quarter = 0; quarter < 8; quarter += 1) {
      await cell.keepAlive();
      await pass(15);
    }
    expect(screen.getByTestId("code-cell-status")).toHaveTextContent(
      "Running…",
    );
  });

  it("is known by the time limit alone where signs of life never come through", async () => {
    await quietCell("Python 3");
    await pass(100);
    expect(status()).toHaveTextContent("Running…");
    // The limit is 60 s: nothing runs so much longer than that.
    await pass(15);
    expect(status()).toHaveTextContent("no exit status");
    // How long this page waited says nothing about the limit.
    expect(screen.getByTestId("code-cell-note")).toHaveTextContent(
      /connection to the sandbox was lost.*The code may still run/,
    );
    expect(screen.queryByText(/about its time limit/)).toBeNull();
  });

  it.each([
    ["Python 3", "result", { png: "A".repeat(60_000) }],
    ["Python 3", "stdout", { data: "x".repeat(60_000) }],
    ["Bash", "stdout", { data: "x".repeat(60_000) }],
  ])(
    "%s: a long %s that comes in pieces is no sign of life",
    async (language, name, data) => {
      const cell = await quietCell(language);
      await cell.send(name, data, 5);
      await pass(90);
      expect(status()).toHaveTextContent("Running…");
    },
  );

  it("takes signs of life that were held back on the way for no such sign", async () => {
    const cell = await quietCell("Python 3");
    await cell.keepAlive(4);
    await cell.keepAlive(4);
    // The last one of a piece may come alone.
    await cell.keepAlive();
    await pass(90);
    expect(status()).toHaveTextContent("Running…");
  });

  it.each([
    ["Python 3", "end"],
    ["Bash", "exit"],
  ])(
    "%s: keeps an end that came before the silence",
    async (language, name) => {
      const cell = await quietCell(language);
      await cell.send(name, { exitCode: 0, executionCount: 4 });
      await pass(115);
      expect(status()).toHaveTextContent("exit 0");
      expect(screen.queryByTestId("code-cell-note")).toBeNull();
    },
  );

  it("is given up when the sandbox never answers", async () => {
    await newCell("Python 3");
    // Waking the sandbox and starting Python take their time.
    await pass(200);
    expect(status()).toHaveTextContent("Starting…");
    await pass(40);
    expect(status()).toHaveTextContent("no exit status");
    expect(screen.getByTestId("code-cell-note")).toHaveTextContent(
      /The sandbox did not answer/,
    );
  });

  it("ends soon after Stop when the sandbox runs no such cell any more", async () => {
    await quietCell("Python 3", {
      cancel: async () => {
        throw Object.assign(new Error("No running command with that id."), {
          status: 404,
        });
      },
    });
    await pressStop();
    expect(screen.queryByText(/could not be stopped/)).toBeNull();
    await pass(4);
    expect(status()).toHaveTextContent("no exit status");
    expect(screen.getByTestId("code-cell-note")).toHaveTextContent(
      /does not run any more/,
    );
  });

  it("waits the whole time again after a second Stop", async () => {
    const answers = [
      () => Promise.reject(new Error("No connection.")),
      () => Promise.resolve({}),
    ];
    await quietCell("Python 3", { cancel: () => answers.shift()() });
    await pressStop();
    await pass(20);
    await pressStop();
    await pass(15);
    expect(status()).toHaveTextContent("Running…");
    await pass(20);
    expect(status()).toHaveTextContent("no exit status");
  });
});
