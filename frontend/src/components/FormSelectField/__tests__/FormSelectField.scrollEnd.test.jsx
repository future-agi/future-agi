import React from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { EnhancedFormSelectField } from "../FormSelectField";

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

const theme = createTheme();
const OPTIONS = [
  { value: "v1", label: "Version 1" },
  { value: "v2", label: "Version 2" },
  { value: "v3", label: "Version 3" },
];

function Harness({ onScrollEnd, isSearchable = false, MenuProps }) {
  const { control } = useForm({ defaultValues: { version: "" } });
  return (
    <ThemeProvider theme={theme}>
      <EnhancedFormSelectField
        control={control}
        fieldName="version"
        label="Version"
        options={OPTIONS}
        isSearchable={isSearchable}
        onScrollEnd={onScrollEnd}
        MenuProps={MenuProps}
      />
    </ThemeProvider>
  );
}

Harness.propTypes = {
  onScrollEnd: PropTypes.func,
  isSearchable: PropTypes.bool,
  MenuProps: PropTypes.object,
};

function scrollPaper(paper, { scrollTop, scrollHeight, clientHeight }) {
  Object.defineProperty(paper, "scrollTop", {
    configurable: true,
    value: scrollTop,
  });
  Object.defineProperty(paper, "scrollHeight", {
    configurable: true,
    value: scrollHeight,
  });
  Object.defineProperty(paper, "clientHeight", {
    configurable: true,
    value: clientHeight,
  });
  fireEvent.scroll(paper);
}

describe("FormSelectField onScrollEnd listener lifecycle", () => {
  it("calls only the latest onScrollEnd once after repeated rerenders", () => {
    const firstOnScrollEnd = vi.fn();
    const secondOnScrollEnd = vi.fn();
    const thirdOnScrollEnd = vi.fn();

    const { rerender } = render(
      <Harness onScrollEnd={firstOnScrollEnd} isSearchable />,
    );

    fireEvent.mouseDown(screen.getByRole("combobox"));
    const searchInput = screen.getByPlaceholderText("Search");

    // Simulate typing and parent rerenders while the menu remains open.
    fireEvent.change(searchInput, { target: { value: "v" } });
    rerender(<Harness onScrollEnd={secondOnScrollEnd} isSearchable />);
    fireEvent.change(searchInput, { target: { value: "ver" } });
    rerender(<Harness onScrollEnd={thirdOnScrollEnd} isSearchable />);

    const paper = screen.getByRole("listbox").parentElement;

    // Away from the bottom -> no callback fires.
    scrollPaper(paper, { scrollTop: 10, scrollHeight: 300, clientHeight: 150 });
    expect(firstOnScrollEnd).not.toHaveBeenCalled();
    expect(secondOnScrollEnd).not.toHaveBeenCalled();
    expect(thirdOnScrollEnd).not.toHaveBeenCalled();

    // At the bottom -> only the latest callback fires, and only once.
    scrollPaper(paper, {
      scrollTop: 150,
      scrollHeight: 300,
      clientHeight: 150,
    });
    expect(firstOnScrollEnd).not.toHaveBeenCalled();
    expect(secondOnScrollEnd).not.toHaveBeenCalled();
    expect(thirdOnScrollEnd).toHaveBeenCalledTimes(1);
  });

  it("merges caller MenuProps.PaperProps.onScroll with onScrollEnd", () => {
    const onScrollEnd = vi.fn();
    const callerOnScroll = vi.fn();

    render(
      <Harness
        onScrollEnd={onScrollEnd}
        MenuProps={{
          PaperProps: {
            "data-testid": "custom-menu-paper",
            onScroll: callerOnScroll,
          },
        }}
      />,
    );

    fireEvent.mouseDown(screen.getByRole("combobox"));
    const paper = screen.getByTestId("custom-menu-paper");

    scrollPaper(paper, {
      scrollTop: 146,
      scrollHeight: 300,
      clientHeight: 150,
    });
    expect(callerOnScroll).toHaveBeenCalledTimes(1);
    expect(onScrollEnd).toHaveBeenCalledTimes(1);
  });
});
