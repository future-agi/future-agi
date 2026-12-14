import { describe, it, expect, vi } from "vitest";
import { createWithFreeName, trainerKeyName } from "../rl.constants";

// A taken name, as the axios interceptor rejects it.
const taken = {
  statusCode: 400,
  result: "Keys with this already name exists.",
};

describe("createWithFreeName", () => {
  it("retries a taken name with (2), (3) and returns the key", async () => {
    const create = vi
      .fn()
      .mockRejectedValueOnce(taken)
      .mockRejectedValueOnce(taken)
      .mockResolvedValueOnce({ apiKey: "a" });

    const result = await createWithFreeName(
      create,
      "RL trainer · x",
      "workspace",
    );

    expect(create.mock.calls.map(([args]) => args.keyName)).toEqual([
      "RL trainer · x",
      "RL trainer · x (2)",
      "RL trainer · x (3)",
    ]);
    expect(result).toEqual({ key: { apiKey: "a" } });
  });

  it("stops on any other refusal with the backend's message", async () => {
    const create = vi.fn().mockRejectedValue({
      statusCode: 403,
      code: "saml_scoped_session",
      detail: "Sign in with your password or OAuth",
    });

    const result = await createWithFreeName(create, "n", "environment");

    expect(create).toHaveBeenCalledTimes(1);
    expect(result).toEqual({ error: "Sign in with your password or OAuth" });
  });

  it("gives up after a bounded number of taken names", async () => {
    const create = vi.fn().mockRejectedValue(taken);

    const result = await createWithFreeName(create, "n", "workspace");

    expect(create).toHaveBeenCalledTimes(10);
    expect(result).toEqual({ error: "Keys with this already name exists." });
  });
});

describe("trainerKeyName", () => {
  it("fits the 100-character key name with a long environment name and (10)", () => {
    const name = trainerKeyName("x".repeat(200), new Date(2026, 11, 10, 9, 5));

    expect(name).toMatch(/^RL trainer · x+… · 2026-12-10 09:05$/);
    expect(`${name} (10)`.length).toBeLessThanOrEqual(100);
  });
});
