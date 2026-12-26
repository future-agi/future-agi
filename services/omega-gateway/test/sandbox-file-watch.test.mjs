import test from "node:test";
import assert from "node:assert/strict";

import { loadConfig } from "../src/policy.mjs";
import { decideRoute } from "../src/routes.mjs";
import {
  cloudEnv,
  fixtureManifest,
  fixturePolicy,
  mintAssertion,
  startGateway,
} from "./helpers.mjs";

const configFor = (t, extra = {}) => loadConfig(cloudEnv(t, extra));
const SANDBOXES = "/workspace/x-fixture/sandboxes";
const SBX_ID = "sbx_0123456789abcdef01234567";

function manifestWithSandboxFileWatch() {
  return fixtureManifest((raw) => {
    if (!raw.classes.role.includes("viewer")) raw.classes.role.unshift("viewer");
    Object.assign(raw.params, {
      sandbox: "[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}",
      filePath:
        "[a-zA-Z0-9._~:@!$&()*+,;=%-]+(?:/[a-zA-Z0-9._~:@!$&()*+,;=%-]+)*",
    });
    raw.routes.push(
      {
        method: "GET",
        path: `${SANDBOXES}/{sandbox}/files`,
        role: "viewer",
        body: "none",
        timeout: "read",
        rate: "read",
      },
      {
        method: "GET",
        path: `${SANDBOXES}/{sandbox}/files/watch`,
        role: "viewer",
        body: "none",
        timeout: "stream",
        rate: "read",
      },
      {
        method: "GET",
        path: `${SANDBOXES}/{sandbox}/files/{filePath}`,
        role: "viewer",
        body: "none",
        timeout: "read",
        rate: "read",
      },
    );
    return raw;
  });
}

test("manifest routes GET .../sandboxes/{sandbox}/files/watch to stream route ahead of files/{filePath}", () => {
  const manifest = manifestWithSandboxFileWatch();

  const watchDecision = decideRoute(
    "GET",
    `${SANDBOXES}/${SBX_ID}/files/watch`,
    manifest,
  );
  assert.equal(watchDecision.allowed, true);
  assert.equal(watchDecision.route.path, `${SANDBOXES}/{sandbox}/files/watch`);
  assert.equal(watchDecision.route.timeout, "stream");
  assert.equal(watchDecision.route.rate, "read");
  assert.equal(watchDecision.route.role, "viewer");

  const fileDecision = decideRoute(
    "GET",
    `${SANDBOXES}/${SBX_ID}/files/notes/hello.txt`,
    manifest,
  );
  assert.equal(fileDecision.allowed, true);
  assert.equal(
    fileDecision.route.path,
    `${SANDBOXES}/{sandbox}/files/{filePath}`,
  );
  assert.equal(fileDecision.route.timeout, "read");
});

test("gateway proxies GET .../sandboxes/:id/files/watch?path=... as SSE and forwards query params", async (t) => {
  const seenUrls = [];
  const { base } = await startGateway(t, {
    config: configFor(t),
    manifest: manifestWithSandboxFileWatch(),
    routePolicy: fixturePolicy(),
    handler: {
      upstream: (url) => {
        seenUrls.push(String(url));
        return new Response(
          new ReadableStream({
            start(controller) {
              const enc = new TextEncoder();
              controller.enqueue(
                enc.encode(
                  `event: heartbeat\ndata: {"sandboxId":"${SBX_ID}","path":"src","status":"watching"}\n\n`,
                ),
              );
              controller.enqueue(
                enc.encode(
                  `id: 1\nevent: change\ndata: {"seq":1,"type":"create","path":"src/new.txt","isDir":false,"size":5}\n\n`,
                ),
              );
              controller.close();
            },
          }),
          {
            status: 200,
            headers: {
              "content-type": "text/event-stream; charset=utf-8",
              "cache-control": "no-cache, no-transform",
            },
          },
        );
      },
    },
  });

  const response = await fetch(
    `${base}${SANDBOXES}/${SBX_ID}/files/watch?path=src&recursive=true`,
    {
      method: "GET",
      headers: {
        authorization: `Bearer ${mintAssertion()}`,
        accept: "text/event-stream",
      },
    },
  );

  assert.equal(response.status, 200);
  assert.match(response.headers.get("content-type") ?? "", /text\/event-stream/);
  const body = await response.text();
  assert.match(body, /event: heartbeat/);
  assert.match(body, /event: change/);
  assert.match(body, /src\/new\.txt/);
  assert.equal(seenUrls.length, 1);
  assert.match(
    seenUrls[0],
    new RegExp(`${SANDBOXES}/${SBX_ID}/files/watch\\?path=src&recursive=true$`),
  );
});
