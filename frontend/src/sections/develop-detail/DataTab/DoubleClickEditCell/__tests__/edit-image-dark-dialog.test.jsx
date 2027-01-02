// The Edit Image dialog in dark mode: a visible border from the page and no
// glowing halo; its disabled Save says what to do.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { customShadows } from "src/theme/custom-shadows";
import { componentsOverrides } from "src/theme/overrides";
import { useEditCellStore } from "../../../states";
import DoubleClickEditCell from "../DoubleClickEditCell";
import EditImageZoom from "../EditImageZoom";

vi.mock("src/components/custom-audio/AudioPlayerModal", () => ({
  default: () => null,
}));

const themeFor = (mode) => {
  const theme = createTheme({
    palette: palette(mode),
    customShadows: customShadows(mode),
  });
  theme.components = componentsOverrides(theme);
  return theme;
};

const mountDialog = (mode) => {
  useEditCellStore.setState({
    editCell: { value: "", colDef: { dataType: "image" }, data: {} },
  });
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={themeFor(mode)}>
        <DoubleClickEditCell dataset="d1" />
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

afterEach(() => {
  cleanup();
  useEditCellStore.setState({ editCell: null });
});

describe("Edit Image dialog surface", () => {
  it("has a hairline border and no halo in dark mode", async () => {
    mountDialog("dark");
    const paper = await screen.findByRole("dialog");
    const style = getComputedStyle(paper);
    expect(style.borderTopStyle).toBe("solid");
    expect(style.borderTopWidth).toBe("1px");
    expect(style.boxShadow).toMatch(/^(none|)$/);
  });

  it("keeps the soft drop shadow in light mode", async () => {
    mountDialog("light");
    const paper = await screen.findByRole("dialog");
    expect(getComputedStyle(paper).boxShadow).not.toBe("none");
  });
});

describe("Edit Image disabled Save", () => {
  const mount = (value) =>
    render(
      <ThemeProvider theme={themeFor("dark")}>
        <EditImageZoom
          params={{ value }}
          setImageZoomModal={vi.fn()}
          onClose={vi.fn()}
          onCellValueChanged={vi.fn()}
        />
      </ThemeProvider>,
    );

  it("says to choose an image when there is none", () => {
    mount("");
    expect(screen.getByTestId("edit-image-save-hint")).toHaveTextContent(
      "Choose an image to save",
    );
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
  });

  it("says to choose a different image when nothing changed", async () => {
    const Original = window.Image;
    window.Image = class {
      set src(_v) {
        this.naturalWidth = 10;
        this.naturalHeight = 10;
        setTimeout(() => this.onload?.(), 0);
      }
    };
    mount("data:image/png;base64,AAAA");
    expect(await screen.findByTestId("edit-image-save-hint")).toHaveTextContent(
      "Choose a different image to save",
    );
    window.Image = Original;
  });

  it("gives the disabled Save readable text in dark mode", () => {
    mount("");
    const save = screen.getByRole("button", { name: "Save image" });
    const want = themeFor("dark").palette.text.secondary;
    const rgb = `rgb(${want
      .slice(1)
      .match(/../g)
      .map((v) => parseInt(v, 16))
      .join(", ")})`;
    expect(getComputedStyle(save).color).toBe(rgb);
  });

  it("makes an enabled Save the brand purple with a white label in dark mode", async () => {
    const Original = window.Image;
    window.Image = class {
      set src(_v) {
        this.naturalWidth = 10;
        this.naturalHeight = 10;
        setTimeout(() => this.onload?.(), 0);
      }
    };
    const { container } = mount("");
    const input = container.querySelector('input[type="file"]');
    const file = new File(["abc"], "cat.png", { type: "image/png" });
    Object.defineProperty(input, "files", { value: [file] });
    input.dispatchEvent(new Event("change", { bubbles: true }));
    const save = await screen.findByRole("button", { name: "Save image" });
    await waitFor(() => expect(save).toBeEnabled());
    const style = getComputedStyle(save);
    const toRgb = (hex) =>
      `rgb(${hex
        .slice(1)
        .match(/../g)
        .map((v) => parseInt(v, 16))
        .join(", ")})`;
    const darkPalette = themeFor("dark").palette.primary;
    expect(style.backgroundColor).toBe(toRgb(darkPalette.main));
    expect(style.color).toBe(toRgb(darkPalette.contrastText));
    window.Image = Original;
  });
});
