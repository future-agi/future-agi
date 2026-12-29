import { describe, expect, it, vi } from "vitest";

import { askOmegaInstall } from "../installProbe";

const jsonResponse = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

describe("askOmegaInstall", () => {
  it("sends same-origin credentials to /omega/api/healthz and reads live state", async () => {
    const fetchImpl = vi.fn(async () => jsonResponse({ live: true }));

    await expect(askOmegaInstall({ fetchImpl })).resolves.toBe("present");
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    const [url, init] = fetchImpl.mock.calls[0];
    expect(url).toBe("/omega/api/healthz");
    expect(init).toMatchObject({
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
  });

  it("reports absent only on 200 JSON { live: false } and unknown otherwise", async () => {
    await expect(
      askOmegaInstall({ fetchImpl: async () => jsonResponse({ live: false }) }),
    ).resolves.toBe("absent");
    await expect(
      askOmegaInstall({
        fetchImpl: async () =>
          new Response("<html></html>", {
            status: 200,
            headers: { "content-type": "text/html" },
          }),
      }),
    ).resolves.toBe("unknown");
    await expect(
      askOmegaInstall({
        fetchImpl: async () => {
          throw new TypeError("Failed to fetch");
        },
      }),
    ).resolves.toBe("unknown");
  });
});
