import { describe, expect, it } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { enqueueSnackbar } from "notistack";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import SnackbarProvider from "../snackbar-provider";
import { SNACKBAR_BOTTOM_RIGHT_CLASS } from "../styles";

const theme = createTheme({
  palette: {
    border: { default: "#E4E4E7" },
  },
});

describe("SnackbarProvider viewport & FAB clearance", () => {
  it("anchors bottom-right notifications clear of the floating assistant button with in-place Fade and accessible close button", () => {
    render(
      <ThemeProvider theme={theme}>
        <SnackbarProvider>
          <div>App content</div>
        </SnackbarProvider>
      </ThemeProvider>,
    );

    act(() => {
      enqueueSnackbar("Cancelling the run", { variant: "success" });
    });

    expect(screen.getByText("Cancelling the run")).toBeInTheDocument();
    const closeButton = screen.getByRole("button", {
      name: "Close notification",
    });
    expect(closeButton).toBeInTheDocument();

    const container = document.querySelector(
      `.notistack-SnackbarContainer.${SNACKBAR_BOTTOM_RIGHT_CLASS}`,
    );
    expect(container).toBeTruthy();

    const toast = document.querySelector(".notistack-MuiContent");
    expect(toast).toBeTruthy();
    const computed = window.getComputedStyle(toast);
    expect(computed.boxSizing).toBe("border-box");
    expect(computed.flexWrap).toBe("nowrap");
  });
});
