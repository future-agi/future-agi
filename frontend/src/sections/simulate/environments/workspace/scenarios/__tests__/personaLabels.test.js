import { describe, it, expect } from "vitest";

import { ageGroupLabel } from "../personaLabels";

describe("ageGroupLabel", () => {
  it("names age ranges and leaves anything else as it is", () => {
    expect(ageGroupLabel("25-32")).toBe("Age 25–32");
    expect(ageGroupLabel("60+")).toBe("Age 60+");
    expect(ageGroupLabel("Ungrouped")).toBe("Ungrouped");
    expect(ageGroupLabel("")).toBe("");
  });
});
