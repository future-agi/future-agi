// OME-609: a request Node's HTTP parser refuses never reaches the gateway's handler. With no
// `clientError` listener Node answers it with its fixed "HTTP/1.1 400 Bad Request\r\nConnection:
// close\r\n\r\n" (431 for header overflow): no body, no content type, nothing logged. An ingress in
// front relays that status with its own `Server: nginx`, which is how the empty "nginx" 400s on
// /omega/api looked. The gateway answers those refusals in JSON and logs a refusal line instead.
import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";
import { loadConfig } from "../src/policy.mjs";
import { cloudEnv, startGateway } from "./helpers.mjs";

/** Write raw bytes to the gateway and read the whole answer (the gateway closes the connection). */
function rawExchange(base, bytes) {
  const { port } = new URL(base);
  return new Promise((resolve, reject) => {
    const socket = net.connect(Number(port), "127.0.0.1", () =>
      socket.write(bytes),
    );
    const chunks = [];
    socket.on("data", (chunk) => chunks.push(chunk));
    socket.on("error", reject);
    socket.setTimeout(5000, () => socket.destroy(new Error("no answer")));
    socket.on("close", () => {
      const text = Buffer.concat(chunks).toString("latin1");
      const split = text.indexOf("\r\n\r\n");
      const [statusLine, ...lines] = text.slice(0, split).split("\r\n");
      const headers = Object.fromEntries(
        lines.map((line) => [
          line.slice(0, line.indexOf(":")).toLowerCase(),
          line.slice(line.indexOf(":") + 1).trim(),
        ]),
      );
      let body = text.slice(split + 4);
      if (/chunked/i.test(headers["transfer-encoding"] ?? "")) {
        let out = "";
        for (let at = 0; ; ) {
          const eol = body.indexOf("\r\n", at);
          const size = parseInt(body.slice(at, eol), 16);
          if (!size) break;
          out += body.slice(eol + 2, eol + 2 + size);
          at = eol + 2 + size + 2;
        }
        body = out;
      }
      resolve({ status: Number(statusLine.split(" ")[1]), headers, body });
    });
  });
}

const request = (extra = "", method = "GET") =>
  `${method} /omega/api/healthz HTTP/1.1\r\nHost: app.example.test\r\n${extra}Connection: close\r\n\r\n`;

async function gateway(t) {
  const refusals = [];
  const config = loadConfig(
    cloudEnv(t, { OMEGA_GATEWAY_BASE_PATH: "/omega/api" }),
  );
  const { base } = await startGateway(t, {
    config,
    refusalLog: (entry) => refusals.push(entry),
  });
  return { base, refusals };
}

for (const [name, bytes, status, error, reason] of [
  [
    "a control byte in a header value",
    request("X-Ctl: a\x01b\r\n"),
    400,
    "bad_request",
    "hpe_invalid_header_token",
  ],
  [
    "a DEL byte in a cookie",
    request("Cookie: a=x\x7fy\r\n"),
    400,
    "bad_request",
    "hpe_invalid_header_token",
  ],
  [
    "a method the parser does not know",
    request("", "FOO"),
    400,
    "bad_request",
    "hpe_invalid_method",
  ],
  [
    "Transfer-Encoding with Content-Length",
    request("Transfer-Encoding: chunked\r\nContent-Length: 3\r\n"),
    400,
    "bad_request",
    "hpe_invalid_content_length",
  ],
  [
    "headers over the limit",
    request(`X-Big: ${"a".repeat(40 * 1024)}\r\n`),
    431,
    "request_headers_too_large",
    "hpe_header_overflow",
  ],
]) {
  test(`${name} is refused in JSON and logged, never Node's empty default`, async (t) => {
    const { base, refusals } = await gateway(t);
    const answer = await rawExchange(base, Buffer.from(bytes, "latin1"));
    assert.equal(answer.status, status);
    assert.match(answer.headers["content-type"] ?? "", /^application\/json/);
    assert.equal(answer.headers["cache-control"], "no-store");
    assert.equal(answer.headers.connection, "close");
    assert.equal(
      Number(answer.headers["content-length"]),
      Buffer.byteLength(answer.body),
    );
    assert.deepEqual(JSON.parse(answer.body), { error, reason });
    // One refusal line, with stable codes only: none of the refused request's bytes.
    assert.deepEqual(refusals, [
      { method: "-", path: "-", status, error, reason },
    ]);
  });
}

test("IAP-sized headers (~18 KiB, every line under ingress-nginx's 8 KiB) reach the app", async (t) => {
  const { base, refusals } = await gateway(t);
  const iap =
    `x-goog-iap-jwt-assertion: ${"b".repeat(1500)}\r\n` +
    [0, 1, 2, 3]
      .map(
        (i) => `Cookie: __Host-GCP_IAP_AUTH_TOKEN_${i}=${"T".repeat(4000)}\r\n`,
      )
      .join("");
  const answer = await rawExchange(base, Buffer.from(request(iap), "latin1"));
  assert.equal(answer.status, 200);
  assert.deepEqual(JSON.parse(answer.body), { live: true });
  assert.deepEqual(refusals, []);
});

test("an HTTP/2 preface sent to the HTTP/1.1 listener keeps the parser's code", async (t) => {
  const { base, refusals } = await gateway(t);
  const preface = "PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n";
  const answer = await rawExchange(base, Buffer.from(preface, "latin1"));
  assert.equal(answer.status, 400);
  assert.deepEqual(JSON.parse(answer.body), {
    error: "bad_request",
    reason: "hpe_paused_h2_upgrade",
  });
  assert.equal(refusals.length, 1);
});

test("the refused connection is closed both ways, even when the client keeps its side open", async (t) => {
  const refusals = [];
  const config = loadConfig(
    cloudEnv(t, { OMEGA_GATEWAY_BASE_PATH: "/omega/api" }),
  );
  const { base, gateway: started } = await startGateway(t, {
    config,
    refusalLog: (entry) => refusals.push(entry),
  });
  const socket = net.connect({
    port: Number(new URL(base).port),
    host: "127.0.0.1",
    allowHalfOpen: true,
  });
  t.after(() => socket.destroy());
  const answered = new Promise((resolve) => socket.once("end", resolve));
  socket.on("data", () => {});
  socket.write(request("X-Ctl: a\x01b\r\n"));
  await answered;
  const connections = () =>
    new Promise((resolve, reject) =>
      started.app.getConnections((error, count) =>
        error ? reject(error) : resolve(count),
      ),
    );
  for (let tries = 0; tries < 50 && (await connections()) > 0; tries += 1)
    await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(await connections(), 0);
  assert.equal(refusals.length, 1);
});

test("a client that closes mid-request is not logged as a parser refusal", async (t) => {
  const { base, refusals } = await gateway(t);
  const socket = net.connect(Number(new URL(base).port), "127.0.0.1");
  t.after(() => socket.destroy());
  const closed = new Promise((resolve) => socket.once("close", resolve));
  socket.on("data", () => {});
  socket.on("error", () => {});
  socket.write(
    "POST /omega/api/healthz HTTP/1.1\r\nHost: app.example.test\r\nContent-Length: 10\r\n\r\nabc",
  );
  socket.end();
  await closed;
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.deepEqual(
    refusals.filter((entry) => entry.method === "-"),
    [],
  );
});
