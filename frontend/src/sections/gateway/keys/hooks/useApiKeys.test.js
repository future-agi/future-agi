import { describe, expect, it } from "vitest";
import { normalizeApiKey } from "./useApiKeys";

describe("normalizeApiKey", () => {
  it("marks active keys with a past expires_at as expired", () => {
    const pastIso = new Date(Date.now() - 60_000).toISOString();
    const key = normalizeApiKey({
      id: "k1",
      status: "active",
      expires_at: pastIso,
    });
    expect(key.status).toBe("expired");
    expect(key.expiresAt).toBe(pastIso);
  });

  it("keeps active keys with a future or null expires_at active", () => {
    const futureIso = new Date(Date.now() + 3600_000).toISOString();
    expect(
      normalizeApiKey({ id: "k2", status: "active", expires_at: futureIso })
        .status,
    ).toBe("active");
    expect(
      normalizeApiKey({ id: "k3", status: "active", expires_at: null }).status,
    ).toBe("active");
  });

  it("preserves revoked status regardless of expires_at", () => {
    const pastIso = new Date(Date.now() - 60_000).toISOString();
    expect(
      normalizeApiKey({ id: "k4", status: "revoked", expires_at: pastIso })
        .status,
    ).toBe("revoked");
  });
});
