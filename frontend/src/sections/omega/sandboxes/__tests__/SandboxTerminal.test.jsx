import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: { display_mode: "oss", features: {} } }),
}));

const { default: SandboxDetailPage } = await import("../SandboxDetailPage");

const ID = sandboxView().id;

beforeEach(() => Object.assign(session, { state: "ready", code: null }));
afterEach(() => vi.useRealTimers());

/** A sandbox whose commands go on until the test says how each one ends. */
function shell(overrides = {}, { slow = false } = {}) {
  const runs = [];
  const exec = vi.fn((_id, input, { onEvent, onAlive }) => {
    const run = { input };
    const done = new Promise((resolve) => {
      run.close = vi.fn(() => resolve({ closed: true }));
      /** A sign of life; `false`: a piece of a long event. */
      run.alive = (isSign = true) => act(async () => onAlive(isSign));
      const tell = (event, json) => act(async () => onEvent({ event, json }));
      run.print = (data) => tell("stdout", { data });
      run.end = async (exit = {}, connection = { ok: true }) => {
        await tell("exit", { exitCode: 0, durationMs: 8, ...exit });
        await act(async () => resolve(connection));
      };
      run.cut = () => act(async () => resolve({ ok: true }));
    });
    runs.push(run);
    const execId = `exec_${runs.length}`;
    run.start = () =>
      act(async () => onEvent({ event: "started", json: { execId } }));
    if (!slow) onEvent({ event: "started", json: { execId } });
    return { close: run.close, done };
  });
  const api = fakeApi({ exec, ...overrides });
  return { api, runs, last: () => runs[runs.length - 1] };
}

async function openTerminal(api) {
  const page = renderSandboxes(<SandboxDetailPage />, {
    api,
    route: `/dashboard/sandboxes/${ID}/run`,
  });
  await screen.findByTestId("terminal-input");
  await screen.findByTestId("run-command-limit");
  return page;
}
const input = () => screen.getByTestId("terminal-input");
const type = (line) => {
  fireEvent.change(input(), { target: { value: line } });
  fireEvent.keyDown(input(), { key: "Enter" });
};
const output = () => screen.getByTestId("terminal-output");
/** What the server says of a command that was ended: no exit code. */
const ENDED = { exitCode: null, signal: "SIGKILL" };
const prompt = () => input().closest("form");
const pass = (seconds) =>
  act(async () => vi.advanceTimersByTimeAsync(seconds * 1000));
const ctrlC = () => fireEvent.keyDown(input(), { key: "c", ctrlKey: true });

describe("the sandbox terminal", () => {
  it("says that the time limit stopped a command, and lets a longer one be picked", async () => {
    const { api, last } = shell();
    await openTerminal(api);
    type("sleep 90; echo job finished");
    await last().end({ ...ENDED, timedOut: true });
    expect(output()).toHaveTextContent("[stopped at the time limit");
    // The Code runner below it may have a limit of the same name.
    const terminal = within(screen.getByTestId("interactive-terminal"));
    fireEvent.mouseDown(terminal.getByLabelText("Stop after"));
    fireEvent.click(await screen.findByRole("option", { name: "5 min" }));
    type("sleep 90; echo job finished");
    expect(last().input.timeoutSeconds).toBe(300);
  });

  it("says that output was cut, and that a connection ended before the command", async () => {
    const { api, last } = shell();
    await openTerminal(api);
    type("seq 1 400000");
    await last().print("158729\n15");
    await last().end({ truncated: true });
    expect(output()).toHaveTextContent("[output cut");
    type("make");
    await last().cut();
    expect(output()).toHaveTextContent(/before the sandbox reported an exit/);
  });

  it("says that a command was killed", async () => {
    const { api, last } = shell();
    await openTerminal(api);
    type("python train.py");
    await last().end({ ...ENDED, durationMs: 1800 });
    expect(output()).toHaveTextContent(
      "[ended without an exit code (SIGKILL) · 1.8 s]",
    );
  });

  it("follows cd only when it worked", async () => {
    const { api, last } = shell();
    await openTerminal(api);
    type("cd nope");
    await last().end({ exitCode: 1 });
    expect(prompt()).toHaveTextContent("/workspace $");
    type("cd a");
    await last().end();
    expect(prompt()).toHaveTextContent("/workspace/a $");
    type("cd ../b");
    await last().end();
    expect(prompt()).toHaveTextContent("/workspace/b $");
    type("ls");
    expect(last().input.cwd).toBe("b");
    await last().end();
    type("cd /tmp");
    await last().end();
    expect(prompt()).toHaveTextContent("/workspace/b $");
    expect(output()).toHaveTextContent("The folder stays /workspace/b");
  });

  it("says once that cd among other commands is not remembered", async () => {
    const { api, last } = shell();
    await openTerminal(api);
    const note = () =>
      output().textContent.split("that is sent alone is remembered").length - 1;
    type("cd nope && ls");
    await last().end({ exitCode: 1 });
    expect(note()).toBe(0);
    type("cd src && ls");
    await last().end();
    expect(prompt()).toHaveTextContent("/workspace $");
    expect(note()).toBe(1);
    type("cd src && make");
    await last().end();
    expect(note()).toBe(1);
    // A cd that stands alone and is not followed is said each time.
    for (const line of ["cd 's'rc", "cd #src"]) {
      type(line);
      await last().end();
    }
    expect(note()).toBe(3);
    expect(prompt()).toHaveTextContent("/workspace $");
  });

  it("goes back to /workspace when its folder was deleted", async () => {
    const { api, last } = shell({
      listFiles: vi.fn(async () => ({ path: "", entries: [] })),
    });
    await openTerminal(api);
    type("cd a");
    await last().end();
    type("ls");
    await last().end({ exitCode: 126 });
    await waitFor(() => expect(prompt()).toHaveTextContent("/workspace $"));
    expect(output()).toHaveTextContent("/workspace/a is not there any more.");
  });

  it("stays in its folder when the list of folders was cut", async () => {
    const { api, last } = shell({
      listFiles: vi.fn(async () => ({
        path: "",
        entries: [],
        truncated: true,
      })),
    });
    await openTerminal(api);
    type("cd a");
    await last().end();
    type("./no-permission.sh");
    await last().end({ exitCode: 126 });
    await waitFor(() => expect(api.listFiles).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.getByTestId("terminal-interrupt")).toBeDisabled(),
    );
    expect(prompt()).toHaveTextContent("/workspace/a $");
  });

  it("stops a command with Ctrl+C from the keyboard and keeps what is typed next", async () => {
    const user = userEvent.setup();
    const { api, last, runs } = shell({ cancelExec: vi.fn(async () => ({})) });
    await openTerminal(api);
    await user.type(input(), "npm start{Enter}");
    await user.type(input(), "ls{Enter}");
    expect(runs).toHaveLength(1);
    expect(input()).toHaveValue("ls");
    await user.keyboard("{Control>}c{/Control}");
    await waitFor(() =>
      expect(api.cancelExec).toHaveBeenCalledWith(ID, "exec_1"),
    );
    await last().end({ ...ENDED, cancelled: true, durationMs: 5100 });
    expect(output()).toHaveTextContent(/\^C\s*\[stopped · 5\.1 s\]/);
    expect(input()).toHaveValue("ls");
    await user.keyboard("{Enter}");
    expect(last().input.command).toBe("ls");
  });

  it("keeps a Ctrl+C pressed before the sandbox has named the command", async () => {
    const { api, last } = shell(
      { cancelExec: vi.fn(async () => ({})) },
      { slow: true },
    );
    await openTerminal(api);
    type("make deploy");
    fireEvent.keyDown(input(), { key: "c", ctrlKey: true });
    fireEvent.keyDown(input(), { key: "c", ctrlKey: true });
    expect(api.cancelExec).not.toHaveBeenCalled();
    await last().start();
    await waitFor(() =>
      expect(api.cancelExec).toHaveBeenCalledWith(ID, "exec_1"),
    );
    expect(output().textContent.split("^C")).toHaveLength(2);
    await last().end({ ...ENDED, cancelled: true });
    // It belongs to that one command only.
    type("ls");
    await last().start();
    expect(api.cancelExec).toHaveBeenCalledTimes(1);
  });

  it("sends pasted lines as lines, and moves among them with the arrow keys", async () => {
    const user = userEvent.setup();
    const { api, last, runs } = shell();
    await openTerminal(api);
    type("ls");
    await last().end();
    await user.click(input());
    await user.paste("rm -rf build\nls data");
    expect(input()).toHaveValue("rm -rf build\nls data");
    // From the second line, Up goes to the first one, not to an older command.
    fireEvent.keyDown(input(), { key: "ArrowUp" });
    fireEvent.keyDown(input(), { key: "ArrowDown" });
    fireEvent.keyDown(input(), { key: "Enter", shiftKey: true });
    expect(input()).toHaveValue("rm -rf build\nls data");
    expect(runs).toHaveLength(1);
    await user.keyboard("{Enter}");
    expect(last().input.command).toBe("rm -rf build\nls data");
    await last().end();
    fireEvent.keyDown(input(), { key: "ArrowUp" });
    expect(input()).toHaveValue("rm -rf build\nls data");
    input().setSelectionRange(0, 0);
    fireEvent.keyDown(input(), { key: "ArrowUp" });
    expect(input()).toHaveValue("ls");
  });

  it("stops waiting when the connection goes silent", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api, last } = shell();
    await openTerminal(api);
    const lost = () => output().textContent.split("lost without a word").length;
    type("python train.py");
    await last().alive();
    await pass(45);
    await last().alive();
    await pass(38);
    expect(lost()).toBe(1);
    await pass(10);
    expect(lost()).toBe(2);
    expect(last().close).toHaveBeenCalled();
    // Without a sign of life only the time limit (60 s) tells.
    type("sleep 50");
    await pass(100);
    expect(lost()).toBe(2);
    await last().end();
    // The middle of a long line of output is no such sign, however often.
    type("cat table.csv");
    await last().alive(false);
    await last().alive(false);
    await last().alive(false);
    await pass(90);
    expect(lost()).toBe(2);
    await last().end();
    type("sleep 50");
    await pass(115);
    expect(lost()).toBe(3);
    type("ls");
    expect(last().input.command).toBe("ls");
  });

  it("stops waiting for a sandbox that never answers", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api, runs } = shell({}, { slow: true });
    await openTerminal(api);
    type("ls");
    const field = screen.getByTestId("run-command");
    fireEvent.change(field, { target: { value: "make test" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(runs).toHaveLength(2));
    // Waking the sandbox takes its time.
    await pass(200);
    runs.forEach((run) => expect(run.close).not.toHaveBeenCalled());
    await pass(40);
    runs.forEach((run) => expect(run.close).toHaveBeenCalled());
    expect(output()).toHaveTextContent("lost without a word");
  });

  it("keeps an end that came before the connection broke", async () => {
    const { api, last } = shell();
    await openTerminal(api);
    type("cd src");
    await last().end({}, { ok: false, message: "Connection lost." });
    expect(output()).not.toHaveTextContent("Connection lost.");
    type("ls");
    expect(last().input.cwd).toBe("src");
  });

  it("ends the wait of the Single command runner in the same way", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api, last, runs } = shell({ cancelExec: vi.fn(async () => ({})) });
    await openTerminal(api);
    const start = async () => {
      const before = runs.length;
      const field = screen.getByTestId("run-command");
      fireEvent.change(field, { target: { value: "make test" } });
      fireEvent.keyDown(field, { key: "Enter" });
      await waitFor(() => expect(runs).toHaveLength(before + 1));
      await last().print("12 passed");
    };
    await start();
    await last().alive();
    await last().alive();
    await pass(38);
    expect(last().close).not.toHaveBeenCalled();
    await pass(12);
    expect(screen.getByText(/was lost without a word/)).toBeVisible();
    expect(screen.getByText("12 passed")).toBeVisible();
    await start();
    fireEvent.click(screen.getByTestId("run-cancel"));
    await pass(31);
    expect(screen.getByText(/did not say that this command has/)).toBeVisible();
    api.cancelExec.mockRejectedValue(
      Object.assign(new Error("No running command with that id."), {
        status: 404,
      }),
    );
    await start();
    fireEvent.click(screen.getByTestId("run-cancel"));
    await pass(4);
    expect(screen.getByText(/does not run any more/)).toBeVisible();
    expect(screen.queryByText(/No running command/)).toBeNull();
    await start();
    await last().end();
    expect(screen.getByText(/exit 0/)).toBeVisible();
  });

  it("stops waiting when nothing says that Ctrl+C has ended the command", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api, last } = shell({ cancelExec: vi.fn(async () => ({})) });
    await openTerminal(api);
    type("sleep 50");
    ctrlC();
    await pass(29);
    expect(last().close).not.toHaveBeenCalled();
    await pass(2);
    expect(output()).toHaveTextContent("did not say that this command has");
    // The sandbox knows no such command: its end is on the way, or lost.
    const gone = Object.assign(new Error("No running command with that id."), {
      status: 404,
    });
    api.cancelExec.mockRejectedValue(gone);
    type("sleep 1");
    ctrlC();
    await pass(1);
    await last().end();
    await pass(5);
    expect(output()).not.toHaveTextContent("does not run any more");
    type("sleep 1");
    ctrlC();
    await pass(4);
    expect(output()).toHaveTextContent("The command does not run any more");
    expect(output()).not.toHaveTextContent("No running command");
    type("ls");
    expect(last().input.command).toBe("ls");
  });

  it("goes on waiting when Ctrl+C could not be sent", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api, last } = shell({
      cancelExec: vi.fn(async () => {
        throw new Error("Your browser couldn't reach Omega.");
      }),
    });
    await openTerminal(api);
    type("sleep 50");
    ctrlC();
    await pass(40);
    expect(output()).toHaveTextContent("couldn't reach Omega");
    expect(last().close).not.toHaveBeenCalled();
  });

  it("keeps its output on the page when the sandbox goes to sleep", async () => {
    let view = sandboxView();
    const { api, last } = shell({ get: vi.fn(async () => view) });
    const { queryClient: client } = await openTerminal(api);
    type("make test");
    await last().print("12 passed\n");
    view = { ...view, state: "hibernated", autoResume: false };
    await act(() => client.invalidateQueries());
    expect(await screen.findByText("This sandbox is hibernated")).toBeVisible();
    expect(output()).toHaveTextContent("12 passed");
    expect(last().close).not.toHaveBeenCalled();
    await last().end({ ...ENDED, cancelled: true });
    expect(output()).toHaveTextContent("[stopped · 8 ms]");
    expect(input()).toBeDisabled();
    view = sandboxView();
    await act(() => client.invalidateQueries());
    await waitFor(() => expect(input()).toBeEnabled());
    expect(output()).toHaveTextContent("12 passed");
  });

  it("runs a command once while Enter is held down", async () => {
    const { api, runs } = shell();
    await openTerminal(api);
    const field = screen.getByTestId("run-command");
    const press = (el, repeat) =>
      fireEvent.keyDown(el, { key: "Enter", repeat });
    fireEvent.change(field, { target: { value: "echo row >> f.csv" } });
    press(field, false);
    await waitFor(() => expect(runs).toHaveLength(1));
    await runs[0].end();
    await screen.findByTestId("run-submit");
    press(field, true);
    // Typed while it ran: a key held since then doesn't send it.
    type("sleep 1");
    fireEvent.change(input(), { target: { value: "make deploy" } });
    await runs[1].end();
    press(input(), true);
    await act(async () => {});
    expect(runs).toHaveLength(2);
    press(input(), false);
    expect(runs).toHaveLength(3);
  });

  it("says that each line is a shell of its own", async () => {
    const { api } = shell();
    await openTerminal(api);
    expect(output()).toHaveTextContent(/Each line runs in a new shell/);
    expect(output()).toHaveTextContent(
      /Variables and activated environments are not/,
    );
  });
});

describe("a running command and the other tabs", () => {
  it("goes on while another tab is open, with its output kept", async () => {
    const { api, runs } = shell();
    await openTerminal(api);
    type("make test");
    fireEvent.change(screen.getByTestId("run-command"), {
      target: { value: "./long-job.sh" },
    });
    fireEvent.click(screen.getByTestId("run-submit"));
    await waitFor(() => expect(runs).toHaveLength(2));
    fireEvent.click(screen.getByTestId("tab-activity"));
    await screen.findByTestId("panel-activity");
    expect(screen.getByTestId("panel-run")).not.toBeVisible();
    await runs[0].print("12 passed\n");
    await runs[1].print("step 9\n");
    expect(runs[0].close).not.toHaveBeenCalled();
    expect(runs[1].close).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("tab-run"));
    expect(output()).toBeVisible();
    expect(output()).toHaveTextContent("12 passed");
    expect(screen.getByText("step 9")).toBeVisible();
  });

  it("makes the browser ask before the window closes, only while it runs", async () => {
    const { api, last } = shell();
    await openTerminal(api);
    const leave = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };
    expect(leave()).toBe(false);
    type("make test");
    expect(leave()).toBe(true);
    await last().end();
    await waitFor(() => expect(leave()).toBe(false));
  });
});
