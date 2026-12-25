import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CAPS, fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { workspace } from "./session-mock";

const live = vi.hoisted(() => ({ on: null, sent: [] }));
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

describe("A live session", () => {
  beforeEach(async () => {
    live.sent.length = 0;
    renderSandboxes(
      <InteractiveTerminal
        sandbox={sandboxView()}
        caps={{ ...CAPS, pty: true }}
      />,
      { api: fakeApi({ channelToken: vi.fn() }) },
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
  });
});
