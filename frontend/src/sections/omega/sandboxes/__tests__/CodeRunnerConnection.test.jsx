import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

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
    calls.push({
      path,
      json: options.json,
      send: async (event, data) => {
        stream.enqueue(
          encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`),
        );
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
});
