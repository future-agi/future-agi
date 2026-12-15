import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import usePhone, { PHONE_QUERY } from "../usePhone";

const Probe = () => <span>{usePhone() ? "phone" : "wide"}</span>;
const original = window.matchMedia;
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

describe("usePhone", () => {
  it("uses the 640 px phone query", () => {
    expect(PHONE_QUERY).toBe("(max-width:639.95px)");
  });
  it.each([
    [390, "phone"],
    [639, "phone"],
    [640, "wide"],
    [1280, "wide"],
  ])("at %i px reads %s", (w, expected) => {
    installViewport(w);
    render(<Probe />);
    expect(screen.getByText(expected)).toBeTruthy();
  });
});
