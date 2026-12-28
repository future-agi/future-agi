import axios from "axios";
import { describe, expect, it } from "vitest";
import { createDemoAdapter } from "../demoMode";
import { createRouter, on, reply } from "../router";

const client = axios.create({
  adapter: createDemoAdapter(
    createRouter([
      on("get /ok/", () => ({ ok: true })),
      on("get /gone/", () => reply(404, { detail: "Gone" })),
    ]),
    { latency: 1 },
  ),
});

describe("demo adapter", () => {
  it("answers without a network", async () => {
    await expect(client.get("/ok/")).resolves.toMatchObject({
      status: 200,
      data: { ok: true },
    });
  });

  it("fails the way a real response does", async () => {
    await expect(client.get("/gone/")).rejects.toMatchObject({
      response: { status: 404, data: { detail: "Gone" } },
    });
  });

  it("stops when the screen cancels", async () => {
    const stop = new AbortController();
    const request = client.get("/ok/", { signal: stop.signal });
    stop.abort();
    await expect(request).rejects.toSatisfy(axios.isCancel);
  });
});
