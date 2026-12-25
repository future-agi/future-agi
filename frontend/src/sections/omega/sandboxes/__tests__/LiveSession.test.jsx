import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CAPS, fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { workspace } from "./session-mock";

const live = vi.hoisted(() => ({ on: null, sent: [], isMute: false }));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
// A shell at the other end: it repeats what it gets, as every terminal does.
vi.mock("../lib/channelClient", () => ({
  openSandboxPtySession: async (on) => {
    live.on = on;
    on.onStarted({ execId: "exec_live" });
    return {
      sendInput: (text) => {
        live.sent.push(text);
        if (live.isMute) return;
        on.onHeard?.();
        on.onData(text === "\u0003" ? "^C\n" : text, "stdout");
      },
      sendResize: (cols, rows) => live.sent.push(`${cols}x${rows}`),
      close: () => {},
    };
  },
}));

const { default: InteractiveTerminal } = await import(
  "../detail/InteractiveTerminal"
);

const field = () => screen.getByTestId("terminal-input");
const enter = (text) => {
  fireEvent.change(field(), { target: { value: text } });
  fireEvent.keyDown(field(), { key: "Enter" });
};
const shown = () => screen.getByTestId("terminal-output").textContent;

const ran = vi.fn(() => ({ close: () => {}, done: new Promise(() => {}) }));

describe("A live session", () => {
  afterEach(() => vi.useRealTimers());
  beforeEach(async () => {
    live.sent.length = 0;
    live.isMute = false;
    ran.mockClear();
    renderSandboxes(
      <InteractiveTerminal
        sandbox={sandboxView()}
        caps={{ ...CAPS, pty: true }}
      />,
      { api: fakeApi({ channelToken: vi.fn(), exec: ran }) },
    );
    fireEvent.click(screen.getByTestId("terminal-pty-connect"));
    await screen.findByTestId("terminal-pty-disconnect");
  });

  it("shows each line once: the shell at the other end repeats it already", () => {
    enter("echo hello");
    expect(live.sent).toEqual(["echo hello\n"]);
    expect(shown().match(/echo hello/g)).toHaveLength(1);
    fireEvent.click(screen.getByTestId("terminal-interrupt"));
    expect(live.sent.at(-1)).toBe("\u0003");
    expect(shown().match(/\^C/g)).toHaveLength(1);
  });

  it("passes on what is typed as it is, also an empty line, which a program may wait for", () => {
    enter("");
    enter("  two spaces first");
    expect(live.sent).toEqual(["\n", "  two spaces first\n"]);
  });

  it("sends nothing after it is lost, until the person has read it", async () => {
    const drop = () =>
      act(() => {
        live.on.onState("closed");
        live.on.onLost("the server was stopped");
      });
    enter("cd /data");
    fireEvent.change(field(), { target: { value: "rm -rf *" } });
    drop();
    expect(shown()).toContain(
      "The live session was lost (the server was stopped).",
    );
    expect(screen.getByTestId("terminal-lost")).toHaveTextContent(
      "The live session was lost (the server was stopped). What you type now runs as a command of its own in /workspace.",
    );
    expect(field()).toHaveAttribute("readonly");
    fireEvent.keyDown(field(), { key: "Enter" });
    fireEvent.submit(field().closest("form"));
    expect(screen.getByTestId("terminal-send")).toBeDisabled();
    expect(screen.getByTestId("terminal-probe-system-id")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(ran).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("terminal-lost-go-on"));
    expect(screen.queryByTestId("terminal-lost")).toBeNull();
    expect(field()).toHaveFocus();
    expect(field()).toHaveValue("rm -rf *");
    enter("ls");
    expect(ran).toHaveBeenCalledTimes(1);
    expect(ran.mock.calls[0][1].command).toBe("ls");
  });

  it("goes on in a new one after it is lost", async () => {
    act(() => {
      live.on.onState("closed");
      live.on.onLost("the connection broke");
    });
    fireEvent.click(screen.getByTestId("terminal-pty-connect"));
    await screen.findByTestId("terminal-pty-disconnect");
    expect(screen.queryByTestId("terminal-lost")).toBeNull();
    enter("ls");
    expect(live.sent).toEqual(["ls\n"]);
    expect(ran).not.toHaveBeenCalled();
  });

  it("says once when nothing at all answers a line", () => {
    vi.useFakeTimers();
    const NOTE = /The sandbox has not answered since your last line/g;
    enter("sleep 60");
    act(() => vi.advanceTimersByTime(60_000));
    expect(shown()).not.toMatch(NOTE);
    live.isMute = true;
    enter("ls");
    act(() => vi.advanceTimersByTime(7_000));
    expect(shown()).not.toMatch(NOTE);
    enter("ls");
    act(() => vi.advanceTimersByTime(60_000));
    expect(shown().match(NOTE)).toHaveLength(1);
  });

  it("speaks of a session, not of protocols, and says when it has ended", async () => {
    const terminal = screen.getByTestId("interactive-terminal");
    expect(terminal).toHaveTextContent("Live session · 96×24");
    expect(terminal.textContent).not.toMatch(/PTY|WebSocket|omega\.channel/);
    act(() => {
      live.on.onExit({ exitCode: 0 });
      live.on.onState("exited");
    });
    await waitFor(() =>
      expect(screen.getByTestId("terminal-pty-connect")).toBeEnabled(),
    );
    expect(shown()).toContain(
      "The live session has ended (exit 0). Each line runs as a command of its own again.",
    );
    // The person ended it: nothing to read first.
    expect(screen.queryByTestId("terminal-lost")).toBeNull();
    expect(field()).not.toHaveAttribute("readonly");
  });
});
