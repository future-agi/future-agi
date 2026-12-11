import { afterEach, describe, expect, it, vi } from "vitest";
import { redirectAfterOrgSetup } from "../common";
import {
  FOREIGN_RETURN_ADDRESSES,
  SAME_SITE_RETURN_ADDRESSES,
} from "src/auth/__tests__/return-address-fixtures";

// Records full page loads instead of performing them.
function captureDocumentNavigation() {
  const browser = window;
  const destinations = [];
  const locationView = {
    get origin() {
      return browser.location.origin;
    },
    get href() {
      return browser.location.href;
    },
    set href(value) {
      destinations.push(value);
    },
  };
  vi.stubGlobal(
    "window",
    new Proxy(browser, {
      get(target, key) {
        return key === "location"
          ? locationView
          : Reflect.get(target, key, target);
      },
    }),
  );
  return destinations;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("leaving org setup", () => {
  it.each(FOREIGN_RETURN_ADDRESSES)(
    "goes to the default landing instead of %s",
    (_label, value) => {
      const destinations = captureDocumentNavigation();

      redirectAfterOrgSetup(value);

      expect(destinations).toEqual(["/dashboard"]);
    },
  );

  it("goes to the caller's landing instead of a foreign address", () => {
    const destinations = captureDocumentNavigation();

    redirectAfterOrgSetup("/\\evil.example", "/dashboard/get-started");

    expect(destinations).toEqual(["/dashboard/get-started"]);
  });

  it.each(SAME_SITE_RETURN_ADDRESSES)("follows %s", (value) => {
    const destinations = captureDocumentNavigation();

    redirectAfterOrgSetup(value);

    expect(destinations).toEqual([value]);
  });
});
