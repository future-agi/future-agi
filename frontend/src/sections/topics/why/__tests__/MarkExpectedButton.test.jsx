import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  markExpected: vi.fn(),
}));
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { enqueueSnackbar } from "src/components/snackbar";
import MarkExpectedButton, { markedToast } from "../MarkExpectedButton";
import { markExpected } from "../whyApi";

const theme = createTheme({ palette: palette("light") });

function renderButton({ role = "Member", marked = false } = {}) {
  const onMarked = vi.fn();
  const view = render(
    <ThemeProvider theme={theme}>
      <AuthContext.Provider value={{ authenticated: true, role }}>
        <MarkExpectedButton
          explanationId="e1"
          marked={marked}
          onMarked={onMarked}
        />
      </AuthContext.Provider>
    </ThemeProvider>,
  );
  return { ...view, onMarked };
}

const button = () => screen.getByRole("button", { name: "Mark as expected" });

beforeEach(() => {
  vi.mocked(markExpected).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("Mark as expected", () => {
  it("says what it does: the charts' break and the alerts' skip", async () => {
    // The design's words. The topic drop alert and an eval monitor on a
    // change now skip a step marked as expected, so the tip says so.
    renderButton();
    fireEvent.mouseOver(button());
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Notes on every chart of this number that the change was expected, and alerts skip this step.",
    );
  });

  it("names the number and the change in its toast when it can", () => {
    expect(markedToast("Tone", "Tone v4")).toBe(
      'Marked as expected. Every Tone chart now shows a "Tone v4" break, and alerts skip this step.',
    );
    expect(markedToast("", "Tone v4")).toBe(
      "Marked as expected. Alerts skip this change.",
    );
    expect(markedToast("Tone", null)).toBe(
      "Marked as expected. Alerts skip this change.",
    );
  });

  it("holds the button while the mark is on its way, then reports it", async () => {
    let finish;
    vi.mocked(markExpected).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const { onMarked } = renderButton();
    fireEvent.click(button());
    expect(button()).toBeDisabled();
    expect(markExpected).toHaveBeenCalledTimes(1);
    expect(onMarked).not.toHaveBeenCalled();

    finish({ id: "m1", kind: "expected" });
    await waitFor(() => expect(onMarked).toHaveBeenCalledTimes(1));
    // It says what follows from it; with no number named, that alerts skip
    // the change.
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Marked as expected. Alerts skip this change.",
      { variant: "success" },
    );
  });

  it("is a disabled Marked once marked", () => {
    renderButton({ marked: true });
    expect(screen.getByRole("button", { name: "Marked" })).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: "Mark as expected" }),
    ).toBeNull();
  });

  it("is disabled for a Viewer, with the reason reachable by keyboard", async () => {
    renderButton({ role: "Viewer" });
    expect(button()).toBeDisabled();
    const holder = button().parentElement;
    // Tab from the page, with no pointer at all.
    await userEvent.tab();
    expect(holder).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Viewers can read this but can't mark it.",
    );
    expect(markExpected).not.toHaveBeenCalled();
  });
});
