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
import MarkExpectedButton from "../MarkExpectedButton";
import { expectedReach, markExpected, markedToast } from "../whyApi";

const theme = createTheme({ palette: palette("light") });

function renderButton({ role = "Member", marked = false, reach } = {}) {
  const onMarked = vi.fn();
  const view = render(
    <ThemeProvider theme={theme}>
      <AuthContext.Provider value={{ authenticated: true, role }}>
        <MarkExpectedButton
          explanationId="e1"
          marked={marked}
          onMarked={onMarked}
          measure="Resolution rate"
          change="Prompt v2.4"
          reach={reach}
        />
      </AuthContext.Provider>
    </ThemeProvider>,
  );
  return { ...view, onMarked };
}

const TOPIC = { everyChart: true, alerts: true };
const EVAL_OWN = { everyChart: false, alerts: true };

const button = () => screen.getByRole("button", { name: "Mark as expected" });

beforeEach(() => {
  vi.mocked(markExpected).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("Mark as expected", () => {
  it("says what it does for a topic: every chart's break and the alerts' skip", async () => {
    // The design's words where they hold: a topic's measure draws the break
    // on every chart of it, and its drop alert skips the step.
    renderButton({ reach: TOPIC });
    fireEvent.mouseOver(button());
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Notes on every chart of this number that the change was expected, and alerts skip this step.",
    );
  });

  it("promises nothing about alerts where none skip the step", async () => {
    renderButton();
    fireEvent.mouseOver(button());
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Notes on the chart that this change was expected.",
    );
    expect(tip).not.toHaveTextContent(/alert/i);
  });

  it("names the number and the change in its toast where every chart shows it", () => {
    expect(markedToast("Tone", "Tone v4", TOPIC)).toBe(
      'Marked as expected. Every Tone chart now shows a "Tone v4" break, and alerts skip this step.',
    );
    // An eval's own change: its monitors on a change skip it.
    expect(markedToast("Tone", "Tone v4", EVAL_OWN)).toBe(
      "Marked as expected. The chart now notes this change as expected, and alerts skip this step.",
    );
    // Anything else: only the chart notes it.
    expect(markedToast("Latency", "Prompt v2.4")).toBe(
      "Marked as expected. The chart now notes this change as expected.",
    );
    expect(markedToast("", "Tone v4", TOPIC)).toBe(
      "Marked as expected. The chart now notes this change as expected, and alerts skip this step.",
    );
  });

  it("reaches every chart and the alerts for a topic, and the alerts for an eval's own change", () => {
    const topic = { request: { metric: { type: "topic_measure" } } };
    expect(expectedReach(topic)).toEqual(TOPIC);
    const evalOwn = {
      request: { metric: { type: "eval_metric" } },
      result: { family: "measurement" },
    };
    expect(expectedReach(evalOwn)).toEqual(EVAL_OWN);
    const latency = {
      request: { metric: { type: "system_metric", id: "latency" } },
      result: { family: "agent" },
    };
    expect(expectedReach(latency)).toEqual({
      everyChart: false,
      alerts: false,
    });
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
    // It says what follows from it: here, only that the chart notes it.
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Marked as expected. The chart now notes this change as expected.",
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
