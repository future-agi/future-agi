import { describe, expect, it, vi } from "vitest";

import { QUICKSTART_DATASET, QUICKSTART_PROMPT } from "../quickstarts";

// A released (non-dev) build whose operator set the API host to this machine,
// e.g. a self-hosted install opened at http://localhost:3000 with its API on
// :8000. That address is the install's own API, not dev noise: without it the
// SDK sends the keys and the dataset to Future AGI cloud. Only a dev build's
// loopback default is left out (quickstarts.loopback.test.js).
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  HOST_API: "http://localhost:8000",
  DEV_BUILD: false,
}));

describe("SDK quickstarts on a self-hosted install at a loopback API host", () => {
  it.each([
    ["dataset", QUICKSTART_DATASET],
    ["prompt", QUICKSTART_PROMPT],
  ])("%s: still points the SDK at this install's API", (_, qs) => {
    const lines = qs.snippets[0].code.split("\n");
    const base = lines.indexOf(
      'os.environ["FI_BASE_URL"] = "http://localhost:8000"',
    );
    expect(base).toBeGreaterThan(-1);
    expect(lines[base - 1]).toBe("# This instance's API");
  });
});
