import { describe, expect, it, vi } from "vitest";

import {
  encodeJsonFrame,
  encodeWindowFrame,
  openSandboxPtySession,
  SERVER_FRAME,
} from "../lib/channelClient";

/** The browser's socket with the server's end in the hands of the test. */
class Socket extends EventTarget {
  readyState = 1;

  sent = [];

  constructor() {
    super();
    Socket.last = this;
  }

  send(frame) {
    this.sent.push(frame);
  }

  close() {
    this.readyState = 3;
  }

  says(frame) {
    this.dispatchEvent(new MessageEvent("message", { data: frame.buffer }));
  }

  ends(code) {
    this.dispatchEvent(new Event("error"));
    this.dispatchEvent(Object.assign(new Event("close"), { code, reason: "" }));
  }
}

async function open() {
  const on = Object.fromEntries(
    ["onState", "onLost", "onHeard", "onExit", "onError"].map((name) => [
      name,
      vi.fn(),
    ]),
  );
  const opening = openSandboxPtySession({
    api: { channelToken: async () => ({ url: "wss://omega.example/c" }) },
    sandboxId: "sbx_1",
    WebSocketImpl: Socket,
    ...on,
  });
  await vi.waitFor(() => expect(Socket.last).toBeTruthy());
  const socket = Socket.last;
  Socket.last = null;
  socket.says(encodeJsonFrame(SERVER_FRAME.hello, 0, {}));
  socket.says(encodeJsonFrame(SERVER_FRAME.started, 1, {}));
  return { socket, on, session: await opening };
}

describe("The channel of a live session", () => {
  it.each([
    [1001, "the server was stopped"],
    [1006, "the connection broke"],
    [4401, "you may not use this sandbox any more"],
    [4410, "the sandbox was hibernated"],
  ])("is lost when it closes without an end (%i)", async (code, why) => {
    const { socket, on } = await open();
    socket.ends(code);
    expect(on.onLost.mock.calls).toEqual([[why]]);
    expect(on.onError).not.toHaveBeenCalled();
  });

  it("is not lost when the shell has ended or the person closes it", async () => {
    const ended = await open();
    ended.socket.says(encodeJsonFrame(SERVER_FRAME.exit, 1, { exitCode: 0 }));
    ended.socket.ends(1000);
    expect(ended.on.onExit).toHaveBeenCalledTimes(1);
    expect(ended.on.onLost).not.toHaveBeenCalled();
    const closed = await open();
    closed.session.close();
    closed.socket.ends(1000);
    expect(closed.on.onLost).not.toHaveBeenCalled();
  });

  it("has heard the server also when it only takes a line", async () => {
    const { socket, on } = await open();
    on.onHeard.mockClear();
    const credit = encodeWindowFrame(1, 3);
    credit[0] = SERVER_FRAME.window;
    socket.says(credit);
    expect(on.onHeard).toHaveBeenCalledTimes(1);
  });
});
