import { afterEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ shown: true, prototype: false }));
vi.mock("src/launch/launchSwitch", () => ({
  isSurfaceShown: (id) => id === "dataset.collab.assignments" && h.shown,
}));
vi.mock("src/utils/prototype", () => ({ isPrototypeMode: () => h.prototype }));

import { collabFieldsServed } from "../collabFilterFields";

afterEach(() => {
  h.shown = true;
  h.prototype = false;
});

describe("the assigned / comments / language filters", () => {
  it("are offered in a real build when the assignments surface is shown", () => {
    expect(collabFieldsServed()).toBe(true);
  });

  it("are not offered when the assignments surface is hidden", () => {
    h.shown = false;
    expect(collabFieldsServed()).toBe(false);
  });

  it("stay offered in the prototype", () => {
    h.shown = false;
    h.prototype = true;
    expect(collabFieldsServed()).toBe(true);
  });
});
