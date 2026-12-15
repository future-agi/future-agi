import { describe, expect, it } from "vitest";
import * as drawerLayer from "../drawerLayer";

describe("right drawer paper width", () => {
  it("is the screen's width on a phone and the given width from sm up", () => {
    expect(drawerLayer.rightDrawerPaperWidth?.("640px")).toEqual({
      xs: "100vw",
      sm: "640px",
    });
  });

  it("sizes to its content from sm up when no width is given", () => {
    expect(drawerLayer.rightDrawerPaperWidth?.()).toEqual({
      xs: "100vw",
      sm: "auto",
    });
  });
});
