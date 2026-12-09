// @vitest-environment jsdom
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import TextDiff, {
  TextDiffLegend,
} from "src/sections/common/ValueViewer/TextDiff";
import { CellValueChange, ChangeItem, FooterNote } from "../ChangeParts";

const original = window.matchMedia;
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

const mount = (ui, width) => {
  installViewport(width);
  return render(<ThemeProvider theme={createTheme()}>{ui}</ThemeProvider>);
};

describe("Save version rows on a phone", () => {
  it("stacks the column name above its change at 390 px", () => {
    mount(
      <ChangeItem label="question">
        <span>new value</span>
      </ChangeItem>,
      390,
    );
    const item = screen.getByTestId("change-item");
    expect(getComputedStyle(item).flexDirection).toBe("column");
    const label = within(item).getByText("question");
    expect(label.nextElementSibling).toHaveTextContent("new value");
  });

  it("keeps the column name beside its change at 1440 px", () => {
    mount(
      <ChangeItem label="question">
        <span>new value</span>
      </ChangeItem>,
      1440,
    );
    expect(
      getComputedStyle(screen.getByTestId("change-item")).flexDirection,
    ).toBe("row");
  });

  it("puts the old value above the new one across the full row at 390 px", () => {
    mount(
      <CellValueChange before="How do I reset" after="How do I reset it" />,
      390,
    );
    const change = screen.getByTestId("cell-change");
    expect(getComputedStyle(change).flexDirection).toBe("column");
    expect(screen.queryByTestId("cell-arrow")).toBeNull();
    const after = screen.getByTestId("cell-after");
    expect(getComputedStyle(after).width).toBe("100%");
    expect(after).toHaveTextContent("How do I reset it");
  });

  it("shows before, an arrow, then after in one row at 1440 px", () => {
    mount(<CellValueChange before="a" after="b" />, 1440);
    expect(
      getComputedStyle(screen.getByTestId("cell-change")).flexDirection,
    ).toBe("row");
    expect(screen.getByTestId("cell-arrow")).toBeTruthy();
  });

  it("puts the footer note on its own line above the buttons at 390 px", () => {
    mount(<FooterNote>Generated columns are not versioned.</FooterNote>, 390);
    const note = screen.getByTestId("save-footer-note");
    expect(getComputedStyle(note).flexBasis).toBe("100%");
    // Clear of the buttons under it: at least 12 px.
    expect(
      parseFloat(getComputedStyle(note).marginBottom),
    ).toBeGreaterThanOrEqual(12);
  });

  it("leaves the footer note beside the buttons at 1440 px", () => {
    mount(<FooterNote>Generated columns are not versioned.</FooterNote>, 1440);
    expect(
      getComputedStyle(screen.getByTestId("save-footer-note")).flexBasis,
    ).not.toBe("100%");
  });
});

describe("Save version legend", () => {
  it("names the colours Added, Changed and Removed for a change list", () => {
    mount(<TextDiffLegend variant="changes" />, 1440);
    expect(screen.getByText("Added")).toBeTruthy();
    expect(screen.getByText("Changed")).toBeTruthy();
    expect(screen.getByText("Removed")).toBeTruthy();
    expect(screen.queryByText("Missing Text")).toBeNull();
    expect(screen.queryByText("New Text")).toBeNull();
  });

  it("keeps Missing Text and New Text for the compare views by default", () => {
    mount(<TextDiffLegend />, 1440);
    expect(screen.getByText("Missing Text")).toBeTruthy();
    expect(screen.getByText("New Text")).toBeTruthy();
  });

  it("still renders a text diff", () => {
    mount(<TextDiff from="a b" to="a c" />, 1440);
    expect(document.body.textContent).toContain("a");
  });
});

describe("Save version row colours match the legend", () => {
  const theme = createTheme({ palette: palette("light") });
  const rgb = (hex) =>
    `rgb(${hex
      .slice(1)
      .match(/../g)
      .map((v) => parseInt(v, 16))
      .join(", ")})`;

  it("colours the old value as removed and the new value as added", () => {
    installViewport(1440);
    render(
      <ThemeProvider theme={theme}>
        <CellValueChange before="old text" after="new text" />
      </ThemeProvider>,
    );
    const before = screen.getByText("old text");
    const after = screen.getByText("new text");
    expect(getComputedStyle(before).color).toBe(
      rgb(theme.palette.status.danger.fg),
    );
    expect(getComputedStyle(after).color).toBe(
      rgb(theme.palette.status.success.fg),
    );
  });
});
