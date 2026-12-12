import { describe, it, expect } from "vitest";
import { usdText } from "../judgeCost";

// E737-4: the Agreement cost lines print cost like every eval summary:
// a real zero is $0.00, a missing cost is the em dash, exact digits are kept.
describe("judge cost text uses the eval summary cost format", () => {
  it("prints a zero cost as $0.00", () => {
    expect(usdText(0)).toBe("$0.00");
  });

  it("prints a missing cost as the em dash", () => {
    expect(usdText(null)).toBe("—");
    expect(usdText(undefined)).toBe("—");
  });

  it("keeps exact sub-cent digits", () => {
    expect(usdText(0.058)).toBe("$0.058");
    expect(usdText(0.0059)).toBe("$0.0059");
    expect(usdText(1.02)).toBe("$1.02");
  });
});
