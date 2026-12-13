import { describe, expect, it } from "vitest";
import { isSameOriginPath } from "src/auth/same-origin-path";
import {
  FOREIGN_RETURN_ADDRESSES,
  SAME_SITE_RETURN_ADDRESSES,
} from "./return-address-fixtures";

describe("a stored return address", () => {
  it.each(FOREIGN_RETURN_ADDRESSES)("is refused with %s", (_label, value) => {
    expect(isSameOriginPath(value)).toBe(false);
  });

  it.each(SAME_SITE_RETURN_ADDRESSES)("is kept for %s", (value) => {
    expect(isSameOriginPath(value)).toBe(true);
  });

  it.each([null, undefined, "", "dashboard"])(
    "is refused when it is %j",
    (value) => {
      expect(isSameOriginPath(value)).toBe(false);
    },
  );
});
