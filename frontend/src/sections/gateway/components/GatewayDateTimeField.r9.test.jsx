import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GatewayDateTimeField from "./GatewayDateTimeField";

// The calendar button sits inside the 32 px field: a muted 16 px outline
// icon, not the theme's 24 px duotone blob pushed past the field's right
// edge by an edge="end" negative margin.

describe("GatewayDateTimeField calendar button", () => {
  it("holds a muted 16 px icon inside the field's right edge", () => {
    render(
      <GatewayDateTimeField label="Start date" value="" onChange={vi.fn()} />,
    );
    const button = screen.getByRole("button", { name: "Choose start date" });
    // No negative end margin that pushes the button over the border.
    expect(button.className).not.toMatch(/MuiIconButton-edgeEnd/);
    const icon = button.querySelector("svg");
    expect(icon).not.toBeNull();
    expect(icon.getAttribute("width")).toBe("16");
    expect(icon.getAttribute("height")).toBe("16");
    // Muted, not the near-black duotone glyph.
    expect(icon.getAttribute("stroke")).toBe("currentColor");
    expect(icon.getAttribute("fill")).toBe("none");
  });
});
