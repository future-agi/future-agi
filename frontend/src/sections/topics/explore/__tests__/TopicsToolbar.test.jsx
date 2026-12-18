import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { MoreMenu } from "../TopicsToolbar";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme({ palette: palette("light"), typography });
const show = (props) =>
  render(
    <ThemeProvider theme={theme}>
      <MoreMenu {...props} />
    </ThemeProvider>,
  );
const open = () =>
  fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
const names = () =>
  screen.getAllByRole("menuitem").map((item) => item.textContent);

describe("MoreMenu", () => {
  it("holds Export CSV alone when given only onExport", () => {
    const onExport = vi.fn();
    show({ onExport });
    open();
    expect(names()).toEqual(["Export CSV"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Export CSV" }));
    expect(onExport).toHaveBeenCalledTimes(1);
  });

  it("lists the given items in order, with counts, dividers and disabled items", () => {
    const review = vi.fn();
    const refresh = vi.fn();
    const { baseElement } = show({
      items: [
        {
          id: "review",
          label: "New topics",
          icon: "solar:stars-minimalistic-linear",
          count: "4",
          onClick: review,
        },
        {
          id: "refresh",
          label: "Refresh",
          icon: "solar:refresh-linear",
          onClick: refresh,
        },
        {
          id: "export",
          label: "Export CSV",
          icon: "solar:download-linear",
          divider: true,
          disabled: true,
          onClick: vi.fn(),
        },
        {
          id: "nothing",
          label: "No handler",
          icon: "solar:download-linear",
        },
      ],
    });
    open();
    // The count sits after the label in the same item.
    expect(names()).toEqual([
      "New topics4",
      "Refresh",
      "Export CSV",
      "No handler",
    ]);
    expect(
      screen.getByRole("menuitem", { name: /^New topics/ }),
    ).toHaveTextContent("4");
    expect(baseElement.querySelectorAll("hr")).toHaveLength(1);
    expect(
      screen.getByRole("menuitem", { name: "Export CSV" }),
    ).toHaveAttribute("aria-disabled", "true");
    // An item with no handler is listed, greyed out.
    expect(
      screen.getByRole("menuitem", { name: "No handler" }),
    ).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(screen.getByRole("menuitem", { name: "Refresh" }));
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(review).not.toHaveBeenCalled();
  });
});
