/**
 * Browser-native binary client for Omega's sandbox WebSocket channel
 * (`omega.channel.v1`), matching `omega-ee`'s `channel/protocol.ts`:
 *
 *   [type: u8][stream: u32 BE][payload: 0..65536 bytes]
 *
 * Supports interactive PTY streams (`pty: { cols, rows, term }`), live
 * `0x06` TIOCSWINSZ resize frames, credit-based flow control (`0x04`/`0x85`),
 * cancel (`0x05`), and clean teardown. Zero external dependencies.
 */

export const CHANNEL_SUBPROTOCOL = "omega.channel.v1";
export const CHANNEL_HEADER_BYTES = 5;
export const MAX_PAYLOAD_BYTES = 64 * 1024;
export const DEFAULT_OUTPUT_WINDOW_BYTES = 256 * 1024;
export const DEFAULT_STDIN_WINDOW_BYTES = 32 * 1024;
export const PTY_DEFAULT_TERM = "xterm-256color";

export const CLIENT_FRAME = Object.freeze({
  exec: 0x01,
  stdin: 0x02,
  stdinEof: 0x03,
  window: 0x04,
  cancel: 0x05,
  resize: 0x06,
});

export const SERVER_FRAME = Object.freeze({
  hello: 0x80,
  stdout: 0x81,
  stderr: 0x82,
  exit: 0x83,
  error: 0x84,
  window: 0x85,
  started: 0x86,
});

const encoder = new TextEncoder();
const decoder = new TextDecoder();

export function encodeFrame(type, stream, payload = new Uint8Array(0)) {
  const bytes = payload instanceof Uint8Array ? payload : new Uint8Array(payload);
  const out = new Uint8Array(CHANNEL_HEADER_BYTES + bytes.length);
  const view = new DataView(out.buffer);
  view.setUint8(0, type);
  view.setUint32(1, stream >>> 0, false);
  out.set(bytes, CHANNEL_HEADER_BYTES);
  return out;
}

export function encodeJsonFrame(type, stream, value) {
  return encodeFrame(type, stream, encoder.encode(JSON.stringify(value)));
}

export function encodeWindowFrame(stream, credit) {
  const payload = new Uint8Array(4);
  new DataView(payload.buffer).setUint32(0, credit >>> 0, false);
  return encodeFrame(CLIENT_FRAME.window, stream, payload);
}

export function encodeResizeFrame(stream, cols, rows) {
  const safeCols = Math.max(1, Math.min(500, Math.round(Number(cols) || 80)));
  const safeRows = Math.max(1, Math.min(200, Math.round(Number(rows) || 24)));
  const payload = new Uint8Array(4);
  const view = new DataView(payload.buffer);
  view.setUint16(0, safeCols, false);
  view.setUint16(2, safeRows, false);
  return encodeFrame(CLIENT_FRAME.resize, stream, payload);
}

export function decodeFrame(buffer) {
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  if (bytes.byteLength < CHANNEL_HEADER_BYTES) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  return {
    type: view.getUint8(0),
    stream: view.getUint32(1, false),
    payload: bytes.subarray(CHANNEL_HEADER_BYTES),
  };
}

/**
 * Resolve the WebSocket URL for a minted channel token.
 *
 * When EE runs behind a same-origin reverse proxy (for example local dev
 * preview at :4300 proxying /omega/api/workspace/sandboxes/* -> 127.0.0.1:4101),
 * EE's self-reported loopback URL is not directly reachable from the browser.
 * Rewrite that internal loopback URL onto the active page's same-origin proxy
 * path while keeping real external origins untouched.
 */
export function resolveChannelWsUrl(
  channelUrl,
  sandboxId,
  { basePath = "/omega/api", locationObj = globalThis.location } = {},
) {
  const fallbackPath = `${basePath}/workspace/sandboxes/${encodeURIComponent(sandboxId)}/channel`;
  if (!locationObj?.host) return channelUrl || fallbackPath;
  const wsProto = locationObj.protocol === "https:" ? "wss:" : "ws:";
  const sameOriginProxy = `${wsProto}//${locationObj.host}${fallbackPath}`;
  if (!channelUrl) return sameOriginProxy;
  try {
    const parsed = new URL(channelUrl);
    const isInternalLoopback =
      (parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost") &&
      parsed.host !== locationObj.host;
    if (isInternalLoopback) return sameOriginProxy;
    return channelUrl;
  } catch {
    return sameOriginProxy;
  }
}

// What the server closes a channel with, in the words of a page.
const LOST_BECAUSE = {
  1001: "the server was stopped",
  4401: "you may not use this sandbox any more",
  4404: "the sandbox is gone",
  4409: "the sandboxes of this workspace were stopped",
  4410: "the sandbox was hibernated",
  4411: "the sandbox was frozen",
};
export const lostBecause = (code) =>
  LOST_BECAUSE[code] ?? "the connection broke";

/**
 * Open one interactive PTY shell over `omega.channel.v1`.
 *
 * `onExit`: the shell has ended. `onLost(why)`: the channel closed without that
 * and nobody here asked for it. `onHeard`: the server sent anything at all; it
 * also says so for each piece of input that it has passed on.
 *
 * Returns a controller `{ sendInput, sendResize, sendCancel, sendEof, close }`.
 */
export async function openSandboxPtySession({
  api,
  sandboxId,
  cols = 96,
  rows = 24,
  argv = ["/bin/sh", "-i"],
  cwd,
  term = PTY_DEFAULT_TERM,
  onData,
  onState,
  onStarted,
  onExit,
  onLost,
  onHeard,
  onError,
  WebSocketImpl = globalThis.WebSocket,
}) {
  if (typeof WebSocketImpl !== "function") {
    throw new Error("WebSocket is not available in this browser.");
  }
  if (typeof api?.channelToken !== "function") {
    throw new Error("Channel token API is not available.");
  }

  onState?.("connecting");
  const channel = await api.channelToken(sandboxId);
  const protocols = channel?.transport?.protocols ?? [
    CHANNEL_SUBPROTOCOL,
    `omega.token.${channel?.token ?? ""}`,
  ];
  const wsUrl = resolveChannelWsUrl(channel?.url, sandboxId);

  const STREAM_ID = 1;
  let closed = false;
  let started = false;
  let stdinCredit = channel?.limits?.stdinWindowBytes ?? DEFAULT_STDIN_WINDOW_BYTES;
  const pendingStdin = [];

  const ws = new WebSocketImpl(wsUrl, protocols);
  ws.binaryType = "arraybuffer";

  const flushStdin = () => {
    if (closed || ws.readyState !== 1) return;
    while (pendingStdin.length > 0 && stdinCredit > 0) {
      const next = pendingStdin[0];
      const chunkLen = Math.min(next.byteLength, stdinCredit, MAX_PAYLOAD_BYTES);
      const slice = next.subarray(0, chunkLen);
      ws.send(encodeFrame(CLIENT_FRAME.stdin, STREAM_ID, slice));
      stdinCredit -= chunkLen;
      if (chunkLen >= next.byteLength) {
        pendingStdin.shift();
      } else {
        pendingStdin[0] = next.subarray(chunkLen);
      }
    }
  };

  const controller = {
    sendInput(text) {
      if (closed || !text) return;
      pendingStdin.push(encoder.encode(String(text)));
      flushStdin();
    },
    sendResize(nextCols, nextRows) {
      if (closed || !started || ws.readyState !== 1) return;
      ws.send(encodeResizeFrame(STREAM_ID, nextCols, nextRows));
    },
    sendCancel() {
      if (closed || !started || ws.readyState !== 1) return;
      ws.send(encodeFrame(CLIENT_FRAME.cancel, STREAM_ID));
    },
    sendEof() {
      if (closed || !started || ws.readyState !== 1) return;
      ws.send(encodeFrame(CLIENT_FRAME.stdinEof, STREAM_ID));
    },
    close() {
      if (closed) return;
      closed = true;
      try {
        if (ws.readyState === 0 || ws.readyState === 1) ws.close(1000, "client_close");
      } catch {
        // Ignore teardown race.
      }
    },
  };

  return new Promise((resolve, reject) => {
    let settled = false;

    const failEarly = (message) => {
      if (!settled) {
        settled = true;
        reject(new Error(message));
      } else {
        onError?.(message);
      }
    };

    ws.addEventListener("open", () => {
      onState?.("handshaking");
    });

    ws.addEventListener("message", (event) => {
      if (closed) return;
      if (!(event.data instanceof ArrayBuffer)) return;
      const frame = decodeFrame(event.data);
      if (!frame) return;
      onHeard?.();

      if (frame.type === SERVER_FRAME.hello && frame.stream === 0) {
        try {
          const hello = JSON.parse(decoder.decode(frame.payload));
          if (Number.isFinite(hello?.stdinWindowBytes)) {
            stdinCredit = hello.stdinWindowBytes;
          }
        } catch {
          // Use default window sizes.
        }
        ws.send(
          encodeJsonFrame(CLIENT_FRAME.exec, STREAM_ID, {
            argv,
            ...(cwd ? { cwd } : {}),
            pty: {
              cols: Math.max(1, Math.min(500, Math.round(cols))),
              rows: Math.max(1, Math.min(200, Math.round(rows))),
              term,
            },
          }),
        );
        return;
      }

      if (frame.type === SERVER_FRAME.started && frame.stream === STREAM_ID) {
        started = true;
        let payload = {};
        try {
          payload = JSON.parse(decoder.decode(frame.payload));
        } catch {
          payload = {};
        }
        if (Number.isFinite(payload.stdinWindowBytes)) {
          stdinCredit = payload.stdinWindowBytes;
        }
        onState?.("connected");
        onStarted?.(payload);
        if (!settled) {
          settled = true;
          resolve(controller);
        }
        flushStdin();
        return;
      }

      if (
        (frame.type === SERVER_FRAME.stdout ||
          frame.type === SERVER_FRAME.stderr) &&
        frame.stream === STREAM_ID
      ) {
        const text = decoder.decode(frame.payload, { stream: true });
        if (text) {
          onData?.(text, frame.type === SERVER_FRAME.stderr ? "stderr" : "stdout");
        }
        if (frame.payload.byteLength > 0 && ws.readyState === 1) {
          ws.send(encodeWindowFrame(STREAM_ID, frame.payload.byteLength));
        }
        return;
      }

      if (frame.type === SERVER_FRAME.window && frame.stream === STREAM_ID) {
        if (frame.payload.byteLength === 4) {
          const view = new DataView(
            frame.payload.buffer,
            frame.payload.byteOffset,
            4,
          );
          stdinCredit += view.getUint32(0, false);
          flushStdin();
        }
        return;
      }

      if (frame.type === SERVER_FRAME.exit && frame.stream === STREAM_ID) {
        let info = {};
        try {
          info = JSON.parse(decoder.decode(frame.payload));
        } catch {
          info = {};
        }
        onState?.("exited");
        onExit?.(info);
        controller.close();
        return;
      }

      if (frame.type === SERVER_FRAME.error) {
        let info = {};
        try {
          info = JSON.parse(decoder.decode(frame.payload));
        } catch {
          info = { message: "Terminal channel error." };
        }
        failEarly(info.message || info.code || "Terminal channel error.");
      }
    });

    ws.addEventListener("error", () => {
      // Once it is open, a close follows and says that it is lost.
      if (!settled)
        failEarly("There was no connection to the server's own address.");
    });

    ws.addEventListener("close", (event) => {
      if (!closed) {
        closed = true;
        if (!settled) {
          settled = true;
          reject(
            new Error(
              event.reason || `Terminal channel closed (${event.code}).`,
            ),
          );
        } else {
          onState?.("closed");
          onLost?.(lostBecause(event.code));
        }
      }
    });
  });
}
