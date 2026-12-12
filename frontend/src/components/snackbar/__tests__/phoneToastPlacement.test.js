import { describe, expect, it } from "vitest";
import { choosePhoneToastTop } from "../phoneToastPlacement";

const stack = { left: 16, right: 374, height: 57 };
const band = (top, bottom, left = 16, right = 374) => ({
  top,
  bottom,
  left,
  right,
});
const choose = (controls, options = {}) =>
  choosePhoneToastTop({ stack, controls, minTop: 56, bottom: 836, ...options });

describe("phone notification band chooser", () => {
  it("prefers the band under the header when it is clear", () => {
    expect(
      choose([band(0, 48), band(56, 98, 0, 16), band(56, 98, 374, 390)]),
    ).toBe(56);
  });

  it("uses the bottom of the safe viewport when the top band is blocked", () => {
    expect(choose([band(54, 86)], { bottom: 812 })).toBe(755);
  });

  it("finds an interior band that fits exactly when both ends are blocked", () => {
    expect(choose([band(56, 250), band(307, 836)])).toBe(250);
  });

  it("minimizes covered control area even when no band is completely clear", () => {
    expect(
      choose([band(56, 140), band(140, 240, 16, 66), band(240, 330)], {
        stack: { ...stack, height: 100 },
        bottom: 330,
      }),
    ).toBe(140);
  });

  it("keeps an overlong stack off the header even if the viewport is too short", () => {
    expect(
      choose([band(80, 100)], {
        stack: { ...stack, height: 100 },
        bottom: 100,
      }),
    ).toBe(56);
  });
});
