import React from "react";
import PropTypes from "prop-types";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import CodeInterpreterPanel from "../detail/CodeInterpreterPanel";
import RunTab from "../detail/RunTab";
import { CAPS, fakeApi, renderSandboxes, sandboxView } from "./helpers";

const refusal = (code, message, detail, status = 409) =>
  Object.assign(new Error(message), {
    state: "refused",
    status,
    code,
    detail,
  });

/** The page follows a moment after each step, as it does in the browser. */
const step = (run, ms = 10) =>
  act(async () => {
    run();
    await new Promise((resolve) => {
      setTimeout(resolve, ms);
    });
  });
/** What a cell prints is drawn a moment later, several events in one go. */
const print = async (run) => {
  await step(run, 110);
  await step(() => {});
};

/**
 * A sandbox whose Python runs until the test says how each cell goes on. Like
 * the real call, it tells each step at once and answers with all of them.
 */
function python(overrides = {}) {
  const cells = [];
  const runCode = vi.fn(
    (_id, input, { signal, onEvent } = {}) =>
      new Promise((resolve, reject) => {
        const answer = {
          stdout: "",
          stderr: "",
          results: [],
          exitCode: 0,
          durationMs: 20,
          executionCount: null,
        };
        const tell = (name, payload) => {
          if (name === "stdout") answer.stdout += payload.data;
          if (name === "result") answer.results.push(payload);
          if (name === "error") answer.error = payload;
          onEvent?.(name, payload);
        };
        signal?.addEventListener("abort", () =>
          resolve({ incomplete: true, exitCode: null }),
        );
        cells.push({
          input,
          start: (extra = {}) =>
            step(() =>
              tell("started", { execId: `exec_${cells.length}`, ...extra }),
            ),
          print: (data) => print(() => tell("stdout", { data })),
          say: (name, payload) => print(() => tell(name, payload)),
          tell,
          end: (extra = {}) => step(() => resolve({ ...answer, ...extra })),
          refuse: (error) => step(() => reject(error)),
        });
      }),
  );
  const exec = vi.fn((_id, _input, { onEvent }) => {
    onEvent({ event: "stdout", json: { data: "from a new process\n" } });
    onEvent({ event: "exit", json: { exitCode: 0, durationMs: 5 } });
    return { done: Promise.resolve({ ok: true, ended: true }) };
  });
  const api = {
    runCode,
    exec,
    cancelExec: vi.fn(async () => ({ cancelled: true })),
    restartCode: vi.fn(async () => ({})),
    resume: vi.fn(async () => ({})),
    ...overrides,
  };
  return { api, cells, last: () => cells[cells.length - 1] };
}

const sandbox = sandboxView();

function Tabs({ state = "active" }) {
  const [tab, setTab] = React.useState("run");
  return (
    <>
      <button type="button" onClick={() => setTab("files")}>
        Files
      </button>
      <button type="button" onClick={() => setTab("run")}>
        Run
      </button>
      {tab === "run" && (
        <CodeInterpreterPanel sandbox={{ ...sandbox, state }} caps={CAPS} />
      )}
    </>
  );
}

Tabs.propTypes = { state: PropTypes.string };

const show = (api, props) => renderSandboxes(<Tabs {...props} />, { api });
const runCell = async (code) => {
  fireEvent.change(screen.getByLabelText("Code interpreter cell"), {
    target: { value: code },
  });
  await step(() => fireEvent.click(screen.getByTestId("code-interpreter-run")));
};
const status = () => screen.getAllByTestId("code-cell-status")[0];

it("runs what stands in the field, also when the page's memory was emptied", async () => {
  const { api } = python({
    runCode: vi.fn(async () => {
      throw refusal("conflict", "Python is busy.", {
        reason: "code_context_busy",
      });
    }),
  });
  const { queryClient } = show(api);
  fireEvent.change(screen.getByLabelText("Code interpreter cell"), {
    target: { value: "print('mine')" },
  });
  queryClient.clear();
  await step(() => fireEvent.click(screen.getByTestId("code-interpreter-run")));
  expect(api.runCode.mock.calls[0][1].code).toBe("print('mine')");
  queryClient.clear();
  await step(() =>
    fireEvent.click(screen.getByTestId("code-interpreter-again")),
  );
  expect(api.runCode.mock.calls[1][1].code).toBe("print('mine')");
});

it("runs it in the language that is shown", async () => {
  const { api } = python();
  const { queryClient } = show(api);
  fireEvent.mouseDown(screen.getByLabelText("Runtime"));
  fireEvent.click(await screen.findByRole("option", { name: "Bash" }));
  fireEvent.change(screen.getByLabelText("Code interpreter cell"), {
    target: { value: "ls" },
  });
  queryClient.clear();
  await step(() => fireEvent.click(screen.getByTestId("code-interpreter-run")));
  expect(api.exec.mock.calls[0][1].command).toContain("ls");
  expect(api.runCode).not.toHaveBeenCalled();
});

it("keeps the newest cells open and the earlier ones behind a button", async () => {
  const { api, last } = python();
  show(api);
  for (const n of [1, 2, 3, 4, 5]) {
    await runCell(`print(${n})`);
    await last().start();
    await last().end();
  }
  const cells = () => screen.getAllByTestId("code-interpreter-cell");
  expect(cells()).toHaveLength(3);
  expect(cells()[0]).toHaveTextContent("print(5)");
  fireEvent.click(screen.getByRole("button", { name: "Show 2 earlier cells" }));
  expect(cells()).toHaveLength(5);
  expect(cells()[4]).toHaveTextContent("print(1)");
  fireEvent.click(screen.getByRole("button", { name: "Hide earlier cells" }));
  expect(cells()).toHaveLength(3);
});

it("leads from the cells to the terminal below them", async () => {
  const { api, last } = python();
  renderSandboxes(
    <RunTab sandbox={sandboxView({ template: "python-data" })} />,
    { api: fakeApi(api) },
  );
  const link = () =>
    screen.queryByRole("button", { name: "Go to browser terminal" });
  expect(link()).toBeNull();
  await runCell("print(1)");
  await last().start();
  fireEvent.click(link());
  expect(screen.getByLabelText("Interactive terminal command")).toHaveFocus();
});

it("keeps the cells of each person apart", async () => {
  const signIn = (person) => sessionStorage.setItem("currentUserId", person);
  const open = (tab) =>
    fireEvent.click(screen.getByRole("button", { name: tab }));
  signIn("ana");
  const { api, last } = python();
  show(api);
  await runCell("print(1)");
  await last().start();
  open("Files");
  signIn("ben");
  open("Run");
  expect(screen.getByLabelText("Code interpreter cell")).not.toHaveValue(
    "print(1)",
  );
  expect(screen.queryByTestId("code-interpreter-cell")).toBeNull();
  // What still arrives goes to the person who started it.
  await last().print("1\n");
  await last().end();
  expect(screen.queryByTestId("code-interpreter-cell")).toBeNull();
  open("Files");
  signIn("ana");
  open("Run");
  expect(screen.getByTestId("code-interpreter-cell")).toHaveTextContent(
    "exit 0",
  );
  sessionStorage.removeItem("currentUserId");
});

describe("a running cell", () => {
  it("shows a result as it comes, and says so when there is nothing to see", async () => {
    const { api, last } = python();
    show(api);
    await runCell("frame");
    await last().start();
    await last().say("result", {
      text: "day",
      html: "<table><tr><th>day</th></tr><tr><td>Mon</td></tr></table>",
    });
    expect(screen.getByTestId("code-cell-table")).toHaveTextContent("Mon");
    await last().end();
    await runCell("widget");
    await last().start();
    await last().say("result", { isMainResult: true, text: "" });
    await last().end();
    expect(status()).toHaveTextContent("exit 0");
    expect(screen.getByText("(no output)")).toBeInTheDocument();
  });

  it("shows output as it comes, its time limit, and can be stopped", async () => {
    const { api, last } = python();
    show(api);
    fireEvent.mouseDown(screen.getByLabelText("Stop after"));
    fireEvent.click(await screen.findByRole("option", { name: "5 min" }));
    await runCell("train()");
    expect(last().input).toEqual({
      language: "python",
      code: "train()",
      timeoutSeconds: 300,
    });
    await last().start();
    await last().print("epoch 1\n");
    await last().print("epoch 2\n");
    expect(screen.getByTestId("code-cell-stdout").textContent).toBe(
      "epoch 1\nepoch 2\n",
    );
    expect(screen.getByTestId("code-interpreter-cell")).toHaveTextContent(
      "of 5 min",
    );
    expect(screen.getByTestId("code-interpreter-run")).toBeDisabled();
    screen.getByTestId("code-cell-stop").focus();
    await step(() => fireEvent.click(screen.getByTestId("code-cell-stop")));
    expect(api.cancelExec).toHaveBeenCalledWith(sandbox.id, "exec_1");
    expect(screen.getByTestId("code-cell-stop")).toBeDisabled();
    await last().say("error", {
      name: "KeyboardInterrupt",
      value: "",
      traceback: ["KeyboardInterrupt: long traceback"],
    });
    expect(screen.queryByText(/long traceback/)).toBeNull();
    await last().end({ exitCode: null, cancelled: true, executionCount: 1 });
    expect(status()).toHaveTextContent("stopped");
    expect(
      screen.getByText("Variables set before that are kept."),
    ).toBeVisible();
    expect(screen.getByTestId("code-interpreter-run")).toBeEnabled();
    expect(screen.getByLabelText("Code interpreter cell")).toHaveFocus();
  });

  it("is stopped as soon as the sandbox has named it, and called stopped only then", async () => {
    const { api, last } = python();
    show(api);
    await runCell("order()");
    await step(() => fireEvent.click(screen.getByTestId("code-cell-stop")));
    expect(screen.getByTestId("code-cell-stop")).toHaveTextContent("Stopping…");
    expect(status()).toHaveTextContent("Starting…");
    expect(api.cancelExec).not.toHaveBeenCalled();
    await last().start();
    expect(api.cancelExec.mock.calls).toEqual([[sandbox.id, "exec_1"]]);
    await waitFor(() => expect(status()).toHaveTextContent("Running…"));
    await last().end({ exitCode: null, cancelled: true, executionCount: 3 });
    await waitFor(() => expect(status()).toHaveTextContent("stopped"));
    expect(screen.getByText("You stopped this cell.")).toBeVisible();
  });

  it("doesn't call a cell stopped when nobody knows that it has ended", async () => {
    const { api, last } = python();
    show(api);
    await runCell("stubborn()");
    await last().start();
    await step(() => fireEvent.click(screen.getByTestId("code-cell-stop")));
    await last().end({ exitCode: null, cancelled: true });
    expect(status()).toHaveTextContent("may still run");
    expect(screen.getByText("You asked this cell to stop.")).toBeVisible();
    expect(screen.getByText(/did not confirm that the code/)).toBeVisible();
    expect(screen.queryByText(/that are kept/)).toBeNull();
  });

  it("stops waiting for a sandbox that never answers, and says what that means", async () => {
    const { api } = python();
    show(api);
    await runCell("x = 1");
    const later = vi.spyOn(globalThis, "setTimeout");
    fireEvent.click(screen.getByTestId("code-cell-stop"));
    const [giveUp] = later.mock.calls.find(([, ms]) => ms === 30_000);
    later.mockRestore();
    await step(giveUp);
    await waitFor(() => expect(status()).toHaveTextContent("no exit status"));
    expect(screen.getByText(/The code may still run/)).toBeVisible();
  });

  it("is given up when nothing says that it has ended after Stop", async () => {
    const { api, last } = python({
      cancelExec: vi.fn(() => new Promise(() => {})),
    });
    show(api);
    await runCell("train()");
    await last().start();
    const later = vi.spyOn(globalThis, "setTimeout");
    fireEvent.click(screen.getByTestId("code-cell-stop"));
    const [giveUp] = later.mock.calls.find(([, ms]) => ms === 30_000);
    later.mockRestore();
    await step(giveUp);
    await waitFor(() => expect(status()).toHaveTextContent("no exit status"));
    expect(
      screen.getByText(/did not say that this cell has ended/),
    ).toBeVisible();
    expect(screen.getByTestId("code-interpreter-run")).toBeEnabled();
  });

  it("leaves nothing of a late Stop to the next cell", async () => {
    let refuse;
    const { api, last } = python({
      cancelExec: vi.fn(
        () =>
          new Promise((_resolve, reject) => {
            refuse = () => reject(refusal("not_found", "No such command.", {}));
          }),
      ),
    });
    show(api);
    await runCell("quick()");
    await last().start();
    await step(() => fireEvent.click(screen.getByTestId("code-cell-stop")));
    await last().end({ executionCount: 1 });
    await step(refuse);
    await runCell("next()");
    await last().start();
    expect(status()).toHaveTextContent("Running…");
    expect(screen.queryByText(/could not be stopped/)).toBeNull();
    expect(screen.getByTestId("code-cell-stop")).toBeEnabled();
  });

  it("knows who stopped it also when the answer to Stop was lost", async () => {
    const { api, last } = python({
      cancelExec: vi.fn(async () => {
        throw new Error("No connection.");
      }),
    });
    show(api);
    await runCell("train()");
    await last().start();
    await step(() => fireEvent.click(screen.getByTestId("code-cell-stop")));
    expect(screen.getByText(/could not be stopped/)).toBeVisible();
    // It can be pressed again.
    expect(screen.getByTestId("code-cell-stop")).toBeEnabled();
    await last().end({ exitCode: null, cancelled: true, executionCount: 1 });
    expect(screen.getByText("You stopped this cell.")).toBeVisible();
    expect(
      screen.getByText("Variables set before that are kept."),
    ).toBeVisible();
    expect(screen.queryByText(/from outside this page/)).toBeNull();
  });

  it("doesn't say that you stopped it when your Stop was refused", async () => {
    const { api, last } = python({
      cancelExec: vi.fn(async () => {
        throw refusal("forbidden", "Not yours.", {}, 403);
      }),
    });
    show(api);
    await runCell("train()");
    await last().start();
    await step(() => fireEvent.click(screen.getByTestId("code-cell-stop")));
    expect(screen.getByText(/could not be stopped/)).toBeVisible();
    await last().end({ exitCode: null, cancelled: true, executionCount: 1 });
    expect(status()).toHaveTextContent("stopped");
    expect(screen.queryByText("You stopped this cell.")).toBeNull();
    expect(screen.getByText(/from outside this page/)).toBeVisible();
  });

  it("is started once by keys that are held down", async () => {
    const { api, last } = python();
    show(api);
    const editor = screen.getByLabelText("Code interpreter cell");
    fireEvent.change(editor, { target: { value: "order()" } });
    const press = (repeat) =>
      step(() =>
        fireEvent.keyDown(editor, { key: "Enter", shiftKey: true, repeat }),
      );
    await press(false);
    await last().start();
    await last().end({ executionCount: 1 });
    await press(true);
    expect(api.runCode).toHaveBeenCalledTimes(1);
    await press(false);
    expect(api.runCode).toHaveBeenCalledTimes(2);
  });

  it("says who stopped it when the sandbox went to sleep under it", async () => {
    const { api, last } = python();
    show(api);
    await runCell("train()");
    await last().start();
    await last().end({ exitCode: null, cancelled: true, executionCount: 1 });
    expect(status()).toHaveTextContent("stopped");
    expect(screen.getByText(/or its sandbox went to sleep/)).toBeVisible();
    expect(screen.queryByText("You stopped this cell.")).toBeNull();
    expect(screen.queryByText(/that are kept/)).toBeNull();
  });

  it("says before the start how long it may take, and afterwards that it took too long", async () => {
    const { api, last } = python();
    show(api);
    expect(screen.getByLabelText("Stop after")).toHaveTextContent("1 min");
    await runCell("train()");
    expect(last().input.timeoutSeconds).toBe(60);
    await last().start();
    await last().end({ exitCode: null, timedOut: true });
    expect(status()).toHaveTextContent("timed out");
    expect(screen.getAllByTestId("code-cell-note")[0]).toHaveTextContent(
      /Told to stop after 1 min\..*pick another time under "Stop after"/,
    );
    await runCell("train(1)");
    await last().start();
    await last().end({ exitCode: null, timedOut: true, executionCount: 2 });
    expect(screen.getAllByTestId("code-cell-note")[0]).toHaveTextContent(
      /^Stopped after 1 min\./,
    );
  });

  it("keeps the newest line in sight, unless somebody scrolled up", async () => {
    const { api, last } = python();
    show(api);
    await runCell("train()");
    await last().start();
    await last().print("epoch 1\n");
    const box = screen.getByTestId("code-cell-printed");
    Object.defineProperty(box, "scrollHeight", { value: 900 });
    Object.defineProperty(box, "clientHeight", { value: 420 });
    await last().print("epoch 2\n");
    await waitFor(() => expect(box.scrollTop).toBe(900));
    box.scrollTop = 100;
    fireEvent.scroll(box);
    await last().print("epoch 3\n");
    expect(box.scrollTop).toBe(100);
  });

  it("goes on while another tab is open, and nothing is lost", async () => {
    const { api, last } = python();
    show(api);
    await runCell("train()");
    await last().start();
    await last().print("epoch 1\n");
    fireEvent.click(screen.getByRole("button", { name: "Files" }));
    expect(screen.queryByTestId("code-interpreter-cell")).toBeNull();
    await last().print("epoch 2\n");
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByTestId("code-cell-stdout").textContent).toBe(
      "epoch 1\nepoch 2\n",
    );
    expect(screen.getByLabelText("Code interpreter cell")).toHaveValue(
      "train()",
    );
    expect(screen.getByTestId("code-cell-stop")).toBeEnabled();
    await last().end();
    expect(status()).toHaveTextContent("exit 0");
  });
});

describe("variables between cells", () => {
  it("runs nothing elsewhere when Python is busy, and offers the ways on", async () => {
    const { api, last } = python();
    show(api);
    await runCell("print(total + 1)");
    await last().refuse(
      refusal("conflict", "Code context default is still running code.", {
        reason: "code_context_busy",
      }),
    );
    expect(screen.getByTestId("code-interpreter-error")).toHaveTextContent(
      /still running a cell: .* or this one if the connection broke just now/,
    );
    expect(screen.queryByText(/not run/)).toBeNull();
    expect(api.exec).not.toHaveBeenCalled();
    expect(screen.queryByTestId("code-interpreter-cell")).toBeNull();
    expect(screen.getByLabelText("Code interpreter cell")).toHaveValue(
      "print(total + 1)",
    );
    fireEvent.click(screen.getByTestId("code-interpreter-restart-busy"));
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Restart Python",
      }),
    );
    expect(
      await screen.findByTestId("code-interpreter-restarted"),
    ).toHaveTextContent("Its variables are cleared");
    expect(api.restartCode).toHaveBeenCalledWith(sandbox.id);
    await runCell("total = 41");
    await last().start();
    await last().end({ executionCount: 1 });
    expect(status()).toHaveTextContent("exit 0");
  });

  it.each([
    ["kernel_failed", /did not start in this sandbox, so the cell was not run/],
    ["timeout", /did not answer, so it is not known whether the cell ran/],
    ["no_answer", /did not answer, so it is not known whether the cell ran/],
  ])(
    "offers to restart Python when it did not come up (%s)",
    async (reason, says) => {
      const { api, last } = python();
      show(api);
      await runCell("x = 1");
      await last().refuse(
        refusal(
          "provider_failed",
          "Restart the context and try again.",
          { reason },
          502,
        ),
      );
      expect(screen.getByTestId("code-interpreter-error")).toHaveTextContent(
        says,
      );
      expect(screen.queryByText(/context/)).toBeNull();
      expect(
        screen.getByTestId("code-interpreter-restart-busy"),
      ).toHaveTextContent("Restart Python");
    },
  );

  it("says that a restart failed, and offers only that again", async () => {
    const { api, last } = python({
      restartCode: vi.fn(async () => {
        throw refusal("provider_failed", "Restart the context.", {
          reason: "kernel_failed",
        });
      }),
    });
    show(api);
    await runCell("x = 1");
    await last().start();
    await last().end({ executionCount: 1 });
    fireEvent.click(screen.getByTestId("code-interpreter-restart"));
    const ask = await screen.findByRole("dialog");
    await step(() =>
      fireEvent.click(
        within(ask).getByRole("button", { name: "Restart Python" }),
      ),
    );
    expect(screen.getByTestId("code-interpreter-error")).toHaveTextContent(
      "Python could not be restarted. It did not start again.",
    );
    expect(screen.queryByTestId("code-interpreter-again")).toBeNull();
    expect(
      screen.getByTestId("code-interpreter-restart-busy"),
    ).toBeInTheDocument();
  });

  it("says that the restart ended a running cell, not that memory ran out", async () => {
    const { api, last } = python();
    show(api);
    await runCell("train()");
    await last().start();
    fireEvent.click(screen.getByTestId("code-interpreter-restart"));
    const ask = await screen.findByRole("dialog");
    await step(() =>
      fireEvent.click(
        within(ask).getByRole("button", { name: "Restart Python" }),
      ),
    );
    const guess = "Python stopped (it may have run out of memory).";
    await last().say("error", { name: "KernelDied", value: guess });
    await last().end({ exitCode: 1, failure: guess });
    expect(screen.queryByText(/out of memory/)).toBeNull();
    expect(
      screen.getByText("You restarted Python while this cell was running."),
    ).toBeVisible();
  });

  it("leaves a running cell's end to Python when the restart failed", async () => {
    const { api, last } = python({
      restartCode: vi.fn(async () => {
        throw refusal("provider_failed", "Restart the context.", {}, 502);
      }),
    });
    show(api);
    await runCell("train()");
    await last().start();
    fireEvent.click(screen.getByTestId("code-interpreter-restart"));
    const ask = await screen.findByRole("dialog");
    await step(() =>
      fireEvent.click(
        within(ask).getByRole("button", { name: "Restart Python" }),
      ),
    );
    const guess = "Python stopped (it may have run out of memory).";
    await last().say("error", { name: "KernelDied", value: guess });
    await last().end({ exitCode: 1, failure: guess });
    expect(screen.getByText(/out of memory/)).toBeVisible();
    expect(screen.queryByText(/You restarted Python/)).toBeNull();
  });

  it("doesn't offer to try again when the person may not run code here", async () => {
    const { api, last } = python();
    show(api);
    await runCell("x = 1");
    await last().refuse(
      refusal("forbidden", "Only its creator can run code in it.", {}, 403),
    );
    expect(screen.getByTestId("code-interpreter-error")).toHaveTextContent(
      "Only its creator can run code in it.",
    );
    expect(screen.queryByTestId("code-interpreter-again")).toBeNull();
  });

  it("asks before it wakes a sandbox that went to sleep", async () => {
    const { api, last } = python();
    show(api);
    await runCell("print(total)");
    await last().refuse(
      refusal("conflict", "Sandbox is hibernated; ...", {
        state: "hibernated",
      }),
    );
    expect(screen.getByTestId("code-interpreter-error")).toHaveTextContent(
      /hibernated, so the cell was not run/,
    );
    expect(api.exec).not.toHaveBeenCalled();
    expect(api.resume).not.toHaveBeenCalled();
    await step(() =>
      fireEvent.click(screen.getByTestId("code-interpreter-again")),
    );
    expect(api.resume).toHaveBeenCalledWith(sandbox.id);
    expect(api.runCode).toHaveBeenCalledTimes(2);
  });

  it("gives somebody who may not resume the sandbox the reason and no button", async () => {
    const { api } = python();
    api.resume.mockRejectedValue(
      refusal("role_forbidden", "Only its owner can resume it.", null, 403),
    );
    show(api, { state: "hibernated" });
    await runCell("print(1)");
    expect(screen.getByTestId("code-interpreter-error")).toHaveTextContent(
      "Only its owner can resume it.",
    );
    expect(screen.queryByTestId("code-interpreter-again")).toBeNull();
    expect(api.runCode).not.toHaveBeenCalled();
  });

  it("says so when Python had to start again after earlier cells", async () => {
    const { api, last } = python();
    show(api);
    await runCell("total = 41");
    await last().start({ created: true });
    await last().end();
    expect(screen.queryByTestId("code-cell-lost-variables")).toBeNull();
    await runCell("print(total)");
    await last().start({ restarted: true });
    expect(screen.getByTestId("code-cell-lost-variables")).toHaveTextContent(
      "Python was started again since the cells below, so their variables are gone.",
    );
    await last().end({ executionCount: 5 });
    // Somebody restarts it in another window: only the count tells.
    await runCell("print(total)");
    await last().start();
    await last().end({ executionCount: 2 });
    expect(screen.getAllByTestId("code-cell-lost-variables")).toHaveLength(2);
    await runCell("total = 41");
    await last().start();
    await last().end({ executionCount: 3 });
    expect(screen.getAllByTestId("code-cell-lost-variables")).toHaveLength(2);
  });

  it("says so too after a cell that was cut off and has no count", async () => {
    const { api, last } = python();
    show(api);
    await runCell("total = 41");
    await last().start({ created: true });
    await last().end({ executionCount: 1 });
    await runCell("train()");
    await last().start();
    await last().end({ exitCode: null, cancelled: true });
    await runCell("print(total)");
    await last().start();
    // Without a restart this would be the third.
    await last().end({ executionCount: 2 });
    expect(screen.getAllByTestId("code-cell-lost-variables")).toHaveLength(1);
    await runCell("print(1)");
    await last().start();
    await last().end({ executionCount: 3 });
    expect(screen.getAllByTestId("code-cell-lost-variables")).toHaveLength(1);
  });

  it("says nothing about variables when the sandbox is not found", async () => {
    const missing = refusal("not_found", "Sandbox not found.", {}, 404);
    const { api, last } = python({
      exec: vi.fn(() => ({
        done: Promise.resolve({
          ok: false,
          message: missing.message,
          status: 404,
        }),
      })),
    });
    show(api);
    await runCell("x = 1");
    await last().refuse(missing);
    expect(
      await screen.findByTestId("code-interpreter-error"),
    ).toHaveTextContent("Sandbox not found.");
    expect(screen.queryByTestId("code-interpreter-fresh")).toBeNull();
    await runCell("x = 1");
    expect(api.runCode).toHaveBeenCalledTimes(2);
  });

  it("says once that a template keeps none, and doesn't ask it again", async () => {
    const { api, last } = python();
    show(api);
    await runCell("total = 41");
    await last().refuse(
      refusal("code_interpreter_unavailable", "Its template is base.", {
        template: "base",
        use: "python-data",
      }),
    );
    expect(await screen.findByText(/from a new process/)).toBeInTheDocument();
    expect(screen.getByTestId("code-interpreter-fresh")).toHaveTextContent(
      /variables are not kept between cells.*Python data template/,
    );
    await runCell("print(total)");
    expect(api.exec).toHaveBeenCalledTimes(2);
    expect(api.exec.mock.calls[1][1].timeoutSeconds).toBe(60);
    expect(api.runCode).toHaveBeenCalledTimes(1);
    expect(screen.getAllByTestId("code-interpreter-fresh")).toHaveLength(1);
  });

  it("shows any other refusal in the server's words", async () => {
    const { api, last } = python();
    show(api);
    await runCell("x");
    await last().refuse(
      refusal("validation", '"code" is too long.', { field: "code" }, 400),
    );
    expect(screen.getByTestId("code-interpreter-error")).toHaveTextContent(
      '"code" is too long.',
    );
    expect(api.exec).not.toHaveBeenCalled();
  });
});

/** A Bash cell whose events the test sends as fast as it likes. */
function bash(overrides = {}) {
  const run = {};
  const exec = vi.fn((_id, _input, { onEvent }) => {
    run.tell = (event, json) => onEvent({ event, json });
    return {
      done: new Promise((resolve) => {
        run.end = (json) =>
          step(() => {
            if (json) run.tell("exit", { exitCode: 0, durationMs: 5, ...json });
            resolve({ ok: true, ended: true });
          });
      }),
    };
  });
  const { api } = python({ exec, ...overrides });
  const start = async (code) => {
    fireEvent.mouseDown(screen.getByLabelText("Runtime"));
    fireEvent.click(await screen.findByRole("option", { name: "Bash" }));
    await runCell(code);
    await step(() => run.tell("started", { execId: `exec_${code}` }));
  };
  return { api, run, start };
}

describe("a cell that prints to both outputs in turn", () => {
  const both = (run, from, to) => {
    for (let i = from; i <= to; i += 1) {
      run.tell("stderr", { data: `+ copy ${i}\n` });
      run.tell("stdout", { data: `copied ${i}\n` });
    }
  };

  it("stays quick over some thousand turns, and Stop is sent meanwhile", async () => {
    const { api, run, start } = bash();
    show(api);
    await start("copy");
    for (let from = 1; from <= 3000; from += 200)
      await print(() => both(run, from, from + 199));
    fireEvent.click(screen.getByTestId("code-cell-stop"));
    expect(api.cancelExec.mock.calls).toEqual([[sandbox.id, "exec_copy"]]);
    await print(() => both(run, 3001, 3400));
    await run.end({ exitCode: null, cancelled: true });

    await waitFor(() => expect(status()).toHaveTextContent("stopped"));
    // One box for all of it, with the newest 2,000 pieces.
    const box = screen.getByTestId("code-cell-printed");
    expect(box.children).toHaveLength(2000);
    expect(box.lastChild).toHaveTextContent("copied 3400");
    expect(box.firstChild).toHaveTextContent("+ copy 2401");
    expect(screen.getByTestId("code-cell-cut")).toHaveTextContent(
      "Earlier output is not shown here.",
    );
  });

  it("keeps all of it, in its order, while there is not too much", async () => {
    const { api, run, start } = bash();
    show(api);
    await start("copy");
    await print(() => both(run, 1, 500));
    await run.end({});
    const box = screen.getByTestId("code-cell-printed");
    expect(box.children).toHaveLength(1000);
    expect(box.textContent.slice(0, 26)).toBe("+ copy 1\ncopied 1\n+ copy 2");
    expect(screen.queryByTestId("code-cell-cut")).toBeNull();
  });

  it("keeps a chart, a table and an error that very much text follows", async () => {
    const png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk";
    const { api, last } = python();
    show(api);
    await runCell("chart()");
    await last().start();
    await last().print("first line\n");
    await last().say("result", { text: "<Figure>", png });
    await last().say("result", {
      text: "a table",
      html: "<table><tr><th>C</th></tr><tr><td>3</td></tr></table>",
    });
    await last().say("error", { name: "Warned", value: "early" });
    await print(() => {
      for (let i = 1; i <= 1200; i += 1) {
        last().tell("stderr", { data: `step ${i}\n` });
        last().tell("stdout", { data: `done ${i}\n` });
      }
    });
    await last().end({ executionCount: 1 });
    expect(screen.getByTestId("code-cell-image")).toBeVisible();
    expect(screen.getByTestId("code-cell-table")).toBeVisible();
    expect(screen.getByTestId("code-cell-error")).toHaveTextContent(
      "Warned: early",
    );
    const text = screen.getByTestId("code-cell-printed");
    expect(text.children).toHaveLength(2000 - 3);
    expect(text.lastChild).toHaveTextContent("done 1200");
    expect(screen.queryByText(/first line/)).toBeNull();
    expect(screen.getByTestId("code-cell-cut")).toBeInTheDocument();
  });

  it("keeps the newest charts, and the newest text, when there are too many", async () => {
    const { api, last } = python();
    show(api);
    await runCell("results()");
    await last().start();
    await print(() => {
      for (let i = 1; i <= 2010; i += 1)
        last().tell("result", { text: `result ${i}` });
      last().tell("stdout", { data: "the end" });
    });
    await last().end({ executionCount: 1 });
    const shown = screen.getAllByTestId("code-cell-result");
    expect(shown).toHaveLength(1999);
    expect(shown[0]).toHaveTextContent("result 12");
    expect(screen.getByTestId("code-cell-printed")).toHaveTextContent(
      "the end",
    );
  }, 60_000);

  it("says at the output limit that charts may be missing too, where there are any", async () => {
    const { api, last } = python();
    show(api);
    await runCell("chart()");
    await last().start();
    await last().end({ executionCount: 1, truncated: true });
    expect(screen.getByTestId("code-cell-note")).toHaveTextContent(
      "Output was truncated at the sandbox output limit. A chart or result that came after that may be missing too",
    );
  });

  it("draws events that come close together in one go", async () => {
    const { api, run, start } = bash();
    const { queryClient } = show(api);
    await start("copy");
    let drawn = 0;
    const end = queryClient.getQueryCache().subscribe(({ type, query }) => {
      if (type === "updated" && query.queryKey[0] === "omega-sandbox-code")
        drawn += 1;
    });
    await print(() => both(run, 1, 400));
    end();
    expect(drawn).toBe(1);
    expect(screen.getByTestId("code-cell-printed")).toHaveTextContent(
      "copied 400",
    );
  });
});

it("gives code back that was typed and not run when Edit replaced it", async () => {
  const { api, last } = python();
  show(api);
  await runCell("print(1)");
  await last().start();
  await last().end();
  const field = screen.getByLabelText("Code interpreter cell");
  const edit = () => fireEvent.click(screen.getByTestId("code-cell-edit"));
  // It holds the text of that cell: nothing is lost.
  edit();
  expect(screen.queryByTestId("code-interpreter-replaced")).toBeNull();
  fireEvent.change(field, { target: { value: "my long draft" } });
  edit();
  expect(field).toHaveValue("print(1)");
  fireEvent.click(screen.getByRole("button", { name: "Bring it back" }));
  expect(field).toHaveValue("my long draft");
  expect(field).toHaveFocus();
  expect(screen.queryByTestId("code-interpreter-replaced")).toBeNull();
});

it("says while Python restarts that it does", async () => {
  let done;
  const { api, last } = python({
    restartCode: vi.fn(
      () =>
        new Promise((resolve) => {
          done = resolve;
        }),
    ),
  });
  show(api);
  await runCell("x = 1");
  await last().start();
  await last().end({ executionCount: 1 });
  fireEvent.click(screen.getByTestId("code-interpreter-restart"));
  const ask = await screen.findByRole("dialog");
  await step(() =>
    fireEvent.click(
      within(ask).getByRole("button", { name: "Restart Python" }),
    ),
  );
  expect(screen.getByText("Restarting Python…")).toBeInTheDocument();
  await step(() => done({}));
  expect(screen.queryByText("Restarting Python…")).toBeNull();
  expect(screen.getByTestId("code-interpreter-restarted")).toBeInTheDocument();
});

describe("the end of a cell", () => {
  it.each([
    [{ exitCode: null, signal: "SIGKILL" }, "no exit code", /SIGKILL/],
    [{ exitCode: null, signal: "SIGTERM" }, "no exit code", /SIGTERM/],
    [{ exitCode: null }, "no exit code", /^Ended without an exit code\.$/],
    [{ exitCode: 137 }, "exit 137", /out of memory/],
  ])("is no good one when it was killed (%j)", async (end, label, note) => {
    const { api, run, start } = bash();
    show(api);
    await start("copy");
    await run.end(end);
    await waitFor(() => expect(status()).toHaveTextContent(label));
    expect(screen.queryByText("(no output)")).toBeNull();
    const notes = screen.getAllByTestId("code-cell-note");
    expect(notes[0]).toHaveTextContent(note);
    expect(notes[notes.length - 1].textContent.includes("out of memory")).toBe(
      end.signal === "SIGKILL" || end.exitCode === 137,
    );
  });

  it("shows text as a terminal would, without its codes", async () => {
    const { api, run, start } = bash();
    show(api);
    await start("copy");
    await print(() => {
      run.tell("stdout", { data: "\u001b[31mred\u001b[0m\n10%\r" });
      run.tell("stdout", { data: "100%\n" });
    });
    await run.end({});
    expect(screen.getByTestId("code-cell-stdout").textContent).toBe(
      "red\n100%\n",
    );
  });

  it("shows the sandbox's own reason when the way to it broke", async () => {
    const { api, run, start } = bash();
    show(api);
    await start("copy");
    await print(() => run.tell("stdout", { data: "copied 1\n" }));
    await run.end({
      exitCode: null,
      error: "Persistent exec channel closed",
      interrupted: true,
    });
    await waitFor(() => expect(status()).toHaveTextContent("no exit status"));
    expect(screen.getByTestId("code-cell-note")).toHaveTextContent(
      "The end of this cell is not known: Persistent exec channel closed. It may have run in part, or not at all.",
    );
    expect(screen.queryByText(/stopped from outside this page/)).toBeNull();
    expect(screen.getByTestId("code-cell-stdout")).toHaveTextContent(
      "copied 1",
    );
  });

  it.each(["before the cell ends", "after it"])(
    "a Stop that is refused %s says nothing above the next cell",
    async (when) => {
      let refuse;
      const cancelExec = vi.fn(
        () =>
          new Promise((_resolve, reject) => {
            refuse = () =>
              step(() =>
                reject(refusal("not_found", "No running command.", {}, 404)),
              );
          }),
      );
      const { api, run, start } = bash({ cancelExec });
      show(api);
      await start("first");
      await step(() => fireEvent.click(screen.getByTestId("code-cell-stop")));
      if (when === "after it") await run.end({});
      await refuse();
      if (when !== "after it") await run.end({});
      await waitFor(() => expect(status()).toHaveTextContent("exit 0"));
      await runCell("second");
      await step(() => run.tell("started", { execId: "exec_second" }));
      await waitFor(() => expect(status()).toHaveTextContent("Running…"));
      expect(screen.queryByText(/could not be stopped/)).toBeNull();
    },
  );
});
