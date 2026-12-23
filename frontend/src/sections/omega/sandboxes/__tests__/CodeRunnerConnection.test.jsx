import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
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
function connection() {
  const calls = [];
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
    calls.push({
      path,
      json: options.json,
      send: async (event, data) => {
        stream.enqueue(
          encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`),
        );
        await settle();
      },
      /** What the server sends when there is nothing else to say. */
      keepAlive: async () => {
        stream.enqueue(encoder.encode(": keep-alive\n\n"));
        await settle();
      },
      cut: async () => {
        stream.error(new TypeError("network error"));
        await settle();
      },
    });
    return { ok: true, response: new Response(body) };
  });
  return { api: createSandboxesApi({ omegaFetch }), calls };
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

  it("keeps the end that came before the connection broke", async () => {
    const { api, calls } = connection();
    renderSandboxes(
      <CodeInterpreterPanel sandbox={sandboxView()} caps={CAPS} />,
      { api },
    );
    await runCell("Python 3", "print(1)");
    await calls[0].send("started", { execId: "exec_1" });
    await calls[0].send("stdout", { data: "1\n" });
    await calls[0].send("end", { exitCode: 0, executionCount: 4 });
    await calls[0].cut();
    await waitFor(() =>
      expect(screen.getByTestId("code-cell-status")).toHaveTextContent(
        "exit 0",
      ),
    );
    expect(screen.getByTestId("code-interpreter-cell")).toHaveTextContent(
      "In [4]",
    );
  });
});

describe("a connection that goes silent without closing", () => {
  afterEach(() => vi.useRealTimers());
  const pass = (seconds) =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(seconds * 1000);
    });
  async function quietCell(language) {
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
    const { api, calls } = connection();
    renderSandboxes(
      <CodeInterpreterPanel sandbox={sandboxView()} caps={CAPS} />,
      { api },
    );
    await runCell(language, "train()");
    await calls[0].send("started", { execId: "exec_1" });
    await calls[0].send("stdout", { data: "epoch 1\n" });
    return calls[0];
  }

  it.each(["Python 3", "Bash"])(
    "%s: is given up, and the next cell can run",
    async (language) => {
      const cell = await quietCell(language);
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
    expect(screen.getByTestId("code-cell-status")).toHaveTextContent(
      "Running…",
    );
    // The limit is 60 s: nothing runs so much longer than that.
    await pass(15);
    expect(screen.getByTestId("code-cell-status")).toHaveTextContent(
      "no exit status",
    );
  });
});
