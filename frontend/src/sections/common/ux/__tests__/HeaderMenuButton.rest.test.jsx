import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { HeaderMenuButton } from "../oneview/HeaderMenu";

afterEach(cleanup);

// At rest the header's menu button takes no room, so a sort arrow sits right
// after the label; it opens up on header hover or focus.
describe("HeaderMenuButton at rest", () => {
  it("takes no width until its header is hovered or focused", () => {
    render(
      <div className="MuiDataGrid-columnHeader">
        <HeaderMenuButton label="Created" onOpen={() => {}} />
      </div>,
    );
    const btn = screen.getByRole("button", { name: "Column menu: Created" });
    expect(getComputedStyle(btn).width).toBe("0px");
  });
});
