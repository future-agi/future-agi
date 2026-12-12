import { describe, expect, it, vi } from "vitest";

import { QUICKSTART_DATASET, QUICKSTART_PROMPT } from "../quickstarts";

// A dev build's API host is the loopback default. It is the developer's own
// machine, not an address a user can copy into code, so the SDK snippets leave
// it out (the SDK then uses its own default). A real host is printed in
// quickstarts.selfhost.test.js.
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  HOST_API: "http://localhost:8000",
}));

describe("SDK quickstarts on a loopback API host", () => {
  it.each([
    ["dataset", QUICKSTART_DATASET],
    ["prompt", QUICKSTART_PROMPT],
  ])("%s: prints no FI_BASE_URL line and no loopback address", (_, qs) => {
    const code = qs.snippets[0].code;
    expect(code).not.toContain("FI_BASE_URL");
    expect(code).not.toMatch(/localhost|127\.0\.0\.1|\[::1\]/);
    expect(code).toContain('os.environ["FI_API_KEY"]');
  });
});
