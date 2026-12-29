import { afterEach, describe, expect, it, vi } from "vitest";
import { focusFirstInvalid } from "../focusFirstInvalid";

afterEach(() => {
  document.body.innerHTML = "";
});

const mount = (html) => {
  document.body.innerHTML = html;
  document.querySelectorAll("[data-scroll]").forEach((el) => {
    el.scrollIntoView = vi.fn();
  });
};

describe("focusFirstInvalid", () => {
  it("scrolls to and focuses the first invalid field in page order", () => {
    mount(`
      <input id="a" />
      <input id="b" aria-invalid="true" data-scroll />
      <input id="c" aria-invalid="true" data-scroll />`);
    expect(focusFirstInvalid()).toBe(true);
    expect(document.activeElement.id).toBe("b");
    expect(document.getElementById("b").scrollIntoView).toHaveBeenCalledWith({
      block: "center",
      behavior: "smooth",
    });
    expect(document.getElementById("c").scrollIntoView).not.toHaveBeenCalled();
  });

  it("does nothing when no field is invalid", () => {
    mount(`<input id="a" /><input id="b" aria-invalid="false" />`);
    expect(focusFirstInvalid()).toBe(false);
  });

  it("skips a disabled invalid field", () => {
    mount(`
      <input id="a" aria-invalid="true" disabled data-scroll />
      <input id="b" aria-invalid="true" data-scroll />`);
    expect(focusFirstInvalid()).toBe(true);
    expect(document.activeElement.id).toBe("b");
  });

  it("respects reduced motion by jumping instead of smooth scrolling", () => {
    window.matchMedia = () => ({ matches: true });
    mount(`<input id="b" aria-invalid="true" data-scroll />`);
    focusFirstInvalid();
    expect(document.getElementById("b").scrollIntoView).toHaveBeenCalledWith({
      block: "center",
      behavior: "auto",
    });
  });
});
