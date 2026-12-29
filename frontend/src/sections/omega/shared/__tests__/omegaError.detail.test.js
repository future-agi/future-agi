import { describe, expect, it } from "vitest";

import { OMEGA_STATE, OmegaError } from "../omegaStates";

describe("OmegaError detail", () => {
  it("keeps the detail it is given, as given", () => {
    const detail = { state: "frozen", other: 1 };
    const error = new OmegaError({
      state: OMEGA_STATE.ERROR,
      status: 409,
      code: "conflict",
      detail,
    });
    expect(error.detail).toBe(detail);
  });

  it("is null for callers that pass none", () => {
    const error = new OmegaError({ state: OMEGA_STATE.NOT_FOUND, status: 404 });
    expect(error.detail).toBeNull();
  });

  it("does not put detail into the message", () => {
    const error = new OmegaError({
      state: OMEGA_STATE.ERROR,
      detail: { state: "frozen" },
    });
    expect(error.message).not.toMatch(/frozen/);
  });
});
