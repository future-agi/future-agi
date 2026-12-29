import { createServer } from "node:http";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import axios from "src/utils/axios";
import { loadHubDeploymentSource as fromHub } from "src/sections/omega/hub/api/deploymentSource";

import { loadHubDeploymentSource } from "../api/hubDeploymentSource";

// The app and the API have two addresses in a default self-hosted install. The
// browser then asks the API first which headers may be sent, and this API
// allows the ones that the real one does. A mocked request cannot see that.
const ALLOWED = [
  "accept",
  "authorization",
  "content-type",
  "x-api-key",
  "x-secret-key",
  "x-workspace-id",
  "x-organization-id",
  "idempotency-key",
  "sentry-trace",
  "baggage",
  "traceparent",
  "tracestate",
  "x-fi-token-transport",
];

let server;
let asked;
let before;

beforeEach(async () => {
  asked = [];
  server = createServer((request, response) => {
    asked.push({ method: request.method, url: request.url });
    const headers = {
      "access-control-allow-origin": request.headers.origin ?? "*",
      "access-control-allow-credentials": "true",
      "access-control-allow-headers": ALLOWED.join(", "),
      "access-control-allow-methods": "GET, OPTIONS",
      "content-type": "application/json",
    };
    if (request.method === "OPTIONS") {
      response.writeHead(200, headers);
      response.end();
      return;
    }
    response.writeHead(404, headers);
    response.end(
      JSON.stringify({
        error: {
          code: "OMEGA_HUB_NOT_FOUND",
          message: "Nothing on the Omega Hub matches this reference.",
        },
      }),
    );
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  before = axios.defaults.baseURL;
  axios.defaults.baseURL = `http://127.0.0.1:${server.address().port}`;
});

afterEach(async () => {
  axios.defaults.baseURL = before;
  await new Promise((done) => server.close(done));
});

describe("a Hub package read from another address", () => {
  it.each([
    ["the Deployments page", loadHubDeploymentSource],
    ["the Hub", fromHub],
  ])("shows the Hub's own answer (%s)", async (_name, load) => {
    await expect(load("acme/refund-desk@1.2.0")).rejects.toMatchObject({
      status: 404,
      message: "Nothing on the Omega Hub matches this reference.",
    });
    expect(asked.at(-1)).toMatchObject({
      method: "GET",
      url: expect.stringMatching(/\/versions\/1\.2\.0\/?\?at=\d+$/),
    });
  });
});
