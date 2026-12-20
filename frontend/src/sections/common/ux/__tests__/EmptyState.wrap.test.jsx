import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import EmptyState from "../EmptyState";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

const longQuery = "no-dataset-0-mx1d7ous";

function renderNoMatch() {
  render(
    <EmptyState
      compact
      icon="mdi:magnify"
      title={`No datasets match "${longQuery}"`}
      body="Search looks at dataset names."
      actions={[
        { label: "Clear search", onClick: () => {} },
        {
          label: `Create dataset named "${longQuery}"`,
          icon: "mdi:plus",
          onClick: () => {},
        },
      ]}
    />,
  );
}

// At 390 px the second action ("Create dataset named …") ran past the
// right edge of the content column and was cut off.
describe("EmptyState actions on a narrow screen", () => {
  it("lets the actions row wrap onto a new line", () => {
    renderNoMatch();
    const clear = screen.getByRole("button", { name: "Clear search" });
    const row = clear.parentElement;
    const style = getComputedStyle(row);
    expect(style.flexWrap).toBe("wrap");
    expect(style.justifyContent).toBe("center");
    expect(style.maxWidth).toBe("100%");
  });

  it("lets a long action label wrap inside the button instead of overflowing", () => {
    renderNoMatch();
    const create = screen.getByRole("button", {
      name: `Create dataset named "${longQuery}"`,
    });
    const style = getComputedStyle(create);
    expect(style.maxWidth).toBe("100%");
    expect(style.whiteSpace).toBe("normal");
    expect(style.overflowWrap).toBe("anywhere");
  });

  it("lets a long title break instead of touching the edge", () => {
    renderNoMatch();
    const title = screen.getByText(`No datasets match "${longQuery}"`);
    const style = getComputedStyle(title);
    expect(style.overflowWrap).toBe("anywhere");
    expect(style.maxWidth).toBe("100%");
  });
});
