// The row panel's tab strip has one hairline under it: the theme's tab rail
// (MuiTabs inset shadow). A <Divider/> right under the tabs doubled it into
// a 2px stroke.
import React from "react";
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import RowPanelShell from "../RowPanelShell";

describe("RowPanelShell tab rail", () => {
  it("draws no extra divider under the tabs", () => {
    render(
      <RowPanelShell
        open
        onClose={() => {}}
        grid={<div>GRID</div>}
        tabs={[
          { value: "row", label: "Row" },
          { value: "raw", label: "Raw" },
        ]}
        tab="row"
      >
        body
      </RowPanelShell>,
    );
    const tabs = screen.getByRole("tablist").closest(".MuiTabs-root");
    const next = tabs.nextElementSibling;
    expect(next?.matches("hr, .MuiDivider-root") ?? false).toBe(false);
  });
});
