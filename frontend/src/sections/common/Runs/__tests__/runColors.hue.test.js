// The first five run colours (the ones every compare page uses) never share a
// hue family: any two differ by at least 40 degrees of hue, in light and dark.
import { describe, expect, it } from "vitest";
import { RUN_PALETTE } from "../runColors";

const hueOf = (hex) => {
  const [r, g, b] = [1, 3, 5].map(
    (i) => parseInt(hex.slice(i, i + 2), 16) / 255,
  );
  const max = Math.max(r, g, b);
  const d = max - Math.min(r, g, b);
  if (d === 0) return 0;
  let h;
  if (max === r) h = ((g - b) / d) % 6;
  else if (max === g) h = (b - r) / d + 2;
  else h = (r - g) / d + 4;
  return (h * 60 + 360) % 360;
};
const apart = (a, b) => {
  const d = Math.abs(hueOf(a) - hueOf(b));
  return Math.min(d, 360 - d);
};

describe("run colour hue families", () => {
  it.each(["light", "dark"])(
    "%s: the first five differ by 40 degrees or more",
    (mode) => {
      const first = RUN_PALETTE[mode].slice(0, 5);
      for (let i = 0; i < first.length; i += 1)
        for (let j = i + 1; j < first.length; j += 1)
          expect(
            apart(first[i], first[j]),
            `${first[i]} vs ${first[j]}`,
          ).toBeGreaterThanOrEqual(40);
    },
  );
});
