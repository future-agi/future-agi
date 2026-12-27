import { describe, expect, it } from "vitest";

import { EVENT_OPTIONS } from "../emailAlertEvents";

describe("emailAlertEvents", () => {
  it("offers budget.warning alongside budget.exceeded", () => {
    expect(EVENT_OPTIONS).toContainEqual({
      value: "budget.warning",
      label: "Budget warning",
    });
    expect(EVENT_OPTIONS).toContainEqual({
      value: "budget.exceeded",
      label: "Budget exceeded",
    });
  });
});
