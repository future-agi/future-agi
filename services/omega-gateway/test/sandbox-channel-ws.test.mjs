import assert from "node:assert/strict";
import crypto from "node:crypto";
import http from "node:http";
import net from "node:net";
import test from "node:test";
import {
  attachSandboxChannelUpgrade,
  matchSandboxChannelPath,
  validateChannelSubprotocolHeader,
} from "../src/sandbox-channel-ws.mjs";

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({ port: addr.port, url: `http://127.0.0.1:${addr.port}` });
    });
  });
}

function close(server) {
  return new Promise((resolve) => {
    server.close(() => resolve());
    server.closeAllConnections?.();
  });
}

function rawUpgrade({ port, path, headers = {} }) {
  return new Promise((resolve, reject) => {
    const socket = net.connect(port, "127.0.0.1", () => {
      const key = crypto.randomBytes(16).toString("base64");
      const allHeaders = {
        Host: `127.0.0.1:${port}`,
        Upgrade: "websocket",
        Connection: "Upgrade",
        "Sec-WebSocket-Key": key,
        "Sec-WebSocket-Version": "13",
        ...headers,
      };
      const lines = [`GET ${path} HTTP/1.1`];
      for (const [k, v] of Object.entries(allHeaders)) {
        lines.push(`${k}: ${v}`);
      }
      socket.write(`${lines.join("\r\n")}\r\n\r\n`);
    });
    let buf = Buffer.alloc(0);
    const onData = (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      const idx = buf.indexOf("\r\n\r\n");
      if (idx !== -1) {
        socket.off("data", onData);
        const headText = buf.subarray(0, idx).toString("utf8");
        const rest = buf.subarray(idx + 4);
        const statusLine = headText.split("\r\n")[0] || "";
        const statusCode = Number(statusLine.split(" ")[1] || 0);
        resolve({ statusCode, headText, rest, socket });
      }
    };
    socket.on("data", onData);
    socket.on("error", reject);
  });
}

test("matchSandboxChannelPath accepts valid sandbox channel paths and rejects traversal/query", () => {
  assert.deepEqual(matchSandboxChannelPath("/workspace/sandboxes/sbx_123/channel"), {
    sandboxId: "sbx_123",
    upstreamPath: "/workspace/sandboxes/sbx_123/channel",
  });
  assert.deepEqual(
    matchSandboxChannelPath("/omega/api/workspace/sandboxes/sbx-1/channel", "/omega/api"),
    {
      sandboxId: "sbx-1",
      upstreamPath: "/workspace/sandboxes/sbx-1/channel",
    },
  );
  assert.equal(matchSandboxChannelPath("/workspace/sandboxes/sbx-1/exec"), null);
  assert.equal(matchSandboxChannelPath("/workspace/sandboxes/../etc/channel"), null);
  assert.equal(
    matchSandboxChannelPath("/workspace/sandboxes/sbx-1/channel?token=leak"),
    null,
  );
});

test("validateChannelSubprotocolHeader requires omega.channel.v1 and omega.token.<token>", () => {
  assert.equal(
    validateChannelSubprotocolHeader("omega.channel.v1, omega.token.abc123"),
    true,
  );
  assert.equal(validateChannelSubprotocolHeader("omega.channel.v1"), false);
  assert.equal(validateChannelSubprotocolHeader("omega.channel.v1, omega.token."), false);
  assert.equal(validateChannelSubprotocolHeader("omega.token.abc123"), false);
  assert.equal(validateChannelSubprotocolHeader(""), false);
});

test("proxies valid sandbox channel WebSocket upgrade, strips caller auth headers, and relays frames", async () => {
  let seenHeaders = null;
  let seenPath = null;
  const sockets = new Set();
  const upstream = http.createServer();
  upstream.on("upgrade", (req, sock) => {
    sockets.add(sock);
    sock.on("close", () => sockets.delete(sock));
    seenHeaders = req.headers;
    seenPath = req.url;
    const accept = crypto
      .createHash("sha1")
      .update(`${req.headers["sec-websocket-key"]}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
      .digest("base64");
    sock.write(
      "HTTP/1.1 101 Switching Protocols\r\n" +
        "Upgrade: websocket\r\n" +
        "Connection: Upgrade\r\n" +
        `Sec-WebSocket-Accept: ${accept}\r\n` +
        "Sec-WebSocket-Protocol: omega.channel.v1\r\n\r\n",
    );
    sock.on("data", (chunk) => {
      sock.write(Buffer.concat([Buffer.from("echo:"), chunk]));
    });
  });
  const up = await listen(upstream);

  const gw = http.createServer((_req, res) => {
    res.writeHead(404);
    res.end();
  });
  attachSandboxChannelUpgrade(gw, {
    config: { remoteBaseUrl: up.url, basePath: "/omega/api" },
  });
  const gwAddr = await listen(gw);

  try {
    const res = await rawUpgrade({
      port: gwAddr.port,
      path: "/omega/api/workspace/sandboxes/sbx-42/channel",
      headers: {
        "Sec-WebSocket-Protocol": "omega.channel.v1, omega.token.tok_live_999",
        Cookie: "session=secret",
        Authorization: "Bearer caller-secret",
        "X-Omega-Assertion": "spoofed-assertion",
      },
    });
    assert.equal(res.statusCode, 101);
    assert.equal(seenPath, "/workspace/sandboxes/sbx-42/channel");
    assert.equal(seenHeaders.cookie, undefined);
    assert.equal(seenHeaders.authorization, undefined);
    assert.equal(seenHeaders["x-omega-assertion"], undefined);
    assert.equal(
      seenHeaders["sec-websocket-protocol"],
      "omega.channel.v1, omega.token.tok_live_999",
    );

    const echoed = await new Promise((resolve) => {
      res.socket.once("data", (d) => resolve(d.toString("utf8")));
      res.socket.write("ping-frame");
    });
    assert.equal(echoed, "echo:ping-frame");
    res.socket.destroy();
  } finally {
    for (const s of sockets) s.destroy();
    await close(gw);
    await close(upstream);
  }
});

test("fails closed with 401 on missing token subprotocol and 404 on non-channel paths", async () => {
  let upstreamHits = 0;
  const upstream = http.createServer();
  upstream.on("upgrade", (_req, sock) => {
    upstreamHits += 1;
    sock.destroy();
  });
  const up = await listen(upstream);

  const gw = http.createServer();
  attachSandboxChannelUpgrade(gw, {
    config: { remoteBaseUrl: up.url, basePath: "" },
  });
  const gwAddr = await listen(gw);

  try {
    const r401 = await rawUpgrade({
      port: gwAddr.port,
      path: "/workspace/sandboxes/sbx-1/channel",
      headers: { "Sec-WebSocket-Protocol": "omega.channel.v1" },
    });
    assert.equal(r401.statusCode, 401);
    r401.socket.destroy();

    const r404 = await rawUpgrade({
      port: gwAddr.port,
      path: "/workspace/sandboxes/sbx-1/exec",
      headers: { "Sec-WebSocket-Protocol": "omega.channel.v1, omega.token.abc" },
    });
    assert.equal(r404.statusCode, 404);
    r404.socket.destroy();

    assert.equal(upstreamHits, 0);
  } finally {
    await close(gw);
    await close(upstream);
  }
});

test("propagates upstream HTTP refusal status cleanly", async () => {
  const upstream = http.createServer((_req, res) => {
    res.writeHead(403, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: "forbidden" }));
  });
  const up = await listen(upstream);

  const gw = http.createServer();
  attachSandboxChannelUpgrade(gw, {
    config: { remoteBaseUrl: up.url, basePath: "" },
  });
  const gwAddr = await listen(gw);

  try {
    const r403 = await rawUpgrade({
      port: gwAddr.port,
      path: "/workspace/sandboxes/sbx-1/channel",
      headers: { "Sec-WebSocket-Protocol": "omega.channel.v1, omega.token.bad" },
    });
    assert.equal(r403.statusCode, 403);
    r403.socket.destroy();
  } finally {
    await close(gw);
    await close(upstream);
  }
});
