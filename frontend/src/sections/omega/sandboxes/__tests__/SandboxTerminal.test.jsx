import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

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

/** A sandbox whose commands go on until the test says how each one ends. */
function shell(overrides = {}) {
  const runs = [];
  const exec = vi.fn((_id, input, { onEvent }) => {
    const run = { input, close: vi.fn() };
    const done = new Promise((resolve) => {
      const tell = (event, json) => act(async () => onEvent({ event, json }));
      run.print = (data) => tell("stdout", { data });
      run.end = async (exit = {}) => {
        await tell("exit", { exitCode: 0, durationMs: 8, ...exit });
        await act(async () => resolve({ ok: true }));
      };
      run.cut = () => act(async () => resolve({ ok: true }));
    });
    runs.push(run);
    onEvent({ event: "started", json: { execId: `exec_${runs.length}` } });
    return { close: run.close, done };
  });
  const api = fakeApi({ exec, ...overrides });
  return { api, runs, last: () => runs[runs.length - 1] };
}

async function openTerminal(api) {
  renderSandboxes(<SandboxDetailPage />, {
    api,
    route: `/dashboard/sandboxes/${ID}/run`,
  });
  await screen.findByTestId("terminal-input");
  await screen.findByTestId("run-command-limit");
}
const input = () => screen.getByTestId("terminal-input");
const type = (line) => {
  fireEvent.change(input(), { target: { value: line } });
  fireEvent.keyDown(input(), { key: "Enter" });
};
const output = () => screen.getByTestId("terminal-output");
const prompt = () => input().closest("form");

describe("the sandbox terminal", () => {
  it("says that the time limit stopped a command, and lets a longer one be picked", async () => {
    const { api, last } = shell();
    await openTerminal(api);
    type("sleep 90; echo job finished");
    await last().end({ exitCode: 137, timedOut: true });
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

  it("stops a command with Ctrl+C from the keyboard and keeps what is typed next", async () => {
    const { api, last, runs } = shell({ cancelExec: vi.fn(async () => ({})) });
    await openTerminal(api);
    type("npm start");
    fireEvent.change(input(), { target: { value: "ls" } });
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(runs).toHaveLength(1);
    expect(input()).toHaveValue("ls");
    expect(input()).toBeEnabled();
    fireEvent.keyDown(input(), { key: "c", ctrlKey: true });
    await waitFor(() =>
      expect(api.cancelExec).toHaveBeenCalledWith(ID, "exec_1"),
    );
    await last().end({ exitCode: 130, cancelled: true, durationMs: 5100 });
    expect(output()).toHaveTextContent(/\^C\s*\[stopped · 5\.1 s\]/);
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
