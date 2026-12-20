import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";

import EmptyLayout from "src/components/EmptyLayout/EmptyLayout";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const theme = createTheme({ palette: palette("light"), typography });

function renderThemed(ui) {
  return render(
    <ThemeProvider theme={theme}>
      <MemoryRouter>{ui}</MemoryRouter>
    </ThemeProvider>,
  );
}

describe("EmptyLayout titleComponent and hideIcon options", () => {
  it("renders the title as a div by default rather than a heading", () => {
    renderThemed(
      <EmptyLayout title="Nothing here yet" description="Add one first." />,
    );

    expect(screen.getByText("Nothing here yet", { exact: true }).tagName).toBe(
      "DIV",
    );
    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
  });

  it.each(["div", "h2", "h3"])(
    "honours titleComponent=%s while preserving typography class",
    (component) => {
      const { unmount } = renderThemed(<EmptyLayout title="Baseline title" />);
      const defaultClass = screen.getByText("Baseline title").className;
      unmount();

      renderThemed(
        <EmptyLayout title="Custom title" titleComponent={component} />,
      );
      const titleEl = screen.getByText("Custom title", { exact: true });
      expect(titleEl.tagName).toBe(component.toUpperCase());
      expect(titleEl.className).toBe(defaultClass);
    },
  );

  it.each([undefined, "/assets/icons/empty-state-test.svg"])(
    "removes the entire icon tile when hideIcon=true (icon=%s)",
    (icon) => {
      const { container, unmount } = renderThemed(
        <EmptyLayout title="Visible icon" icon={icon} />,
      );
      const titleGroup = screen.getByText("Visible icon").parentElement;
      expect(titleGroup?.parentElement?.children).toHaveLength(2);
      if (icon) {
        expect(container.querySelector(".svg-color")).toBeInTheDocument();
      }
      unmount();

      const { container: hiddenContainer } = renderThemed(
        <EmptyLayout title="Hidden icon" icon={icon} hideIcon />,
      );
      const hiddenGroup = screen.getByText("Hidden icon").parentElement;
      expect(hiddenGroup?.parentElement?.children).toHaveLength(1);
      expect(hiddenGroup?.parentElement?.firstElementChild).toBe(hiddenGroup);
      expect(
        hiddenContainer.querySelector(".svg-color"),
      ).not.toBeInTheDocument();
    },
  );
});
